"""In-process pub/sub stream hub keyed by (platform, chat_id).

The gateway's stream worker thread publishes token deltas via
``publish_threadsafe``; delivery hops onto each subscriber's event loop with
``call_soon_threadsafe``. Queues are bounded — a stalled subscriber drops its
own events, never blocks the agent.

Salvaged, byte-for-byte, from the original in-tree Keryx side-channel (the
coalescing is the load-bearing part: it keeps a fast brain from overflowing a
bounded queue and dropping a token, which would break the client's stream/commit
byte-match). Nothing here touches hermes-agent internals, so it unit-tests
standalone.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

logger = logging.getLogger("keryx_stream.hub")

# Per-subscriber event buffer. Generous relative to token rate x ping interval.
_QUEUE_MAX = 2048


class _Subscription:
    __slots__ = ("loop", "queue")

    def __init__(
        self,
        queue: asyncio.Queue[tuple[str, str | None]],
        loop: asyncio.AbstractEventLoop,
    ):
        self.queue = queue
        self.loop = loop


class KeryxStreamHub:
    """In-process pub/sub keyed by (platform, chat_id)."""

    def __init__(self) -> None:
        self._subs: dict[tuple[str, str], list[_Subscription]] = {}
        self._lock = threading.Lock()
        # Last time a frame for a key came from the plugin's own hooks or a forwarder (anything
        # but a follower, follow.py). A follower stands down while this is fresh, so a turn is
        # never painted twice. Bounded: only keys published in the last window are kept.
        self._native_at: dict[tuple[str, str], float] = {}

    @staticmethod
    def _key(platform: str, chat_id: str) -> tuple[str, str]:
        return (str(platform).strip().lower(), str(chat_id).strip())

    def subscribe(self, platform: str, chat_id: str) -> _Subscription:
        sub = _Subscription(
            asyncio.Queue(maxsize=_QUEUE_MAX), asyncio.get_running_loop()
        )
        key = self._key(platform, chat_id)
        with self._lock:
            self._subs.setdefault(key, []).append(sub)
        logger.info("keryx subscriber attached: %s", key)
        return sub

    def unsubscribe(self, platform: str, chat_id: str, sub: _Subscription) -> None:
        key = self._key(platform, chat_id)
        with self._lock:
            lst = self._subs.get(key)
            if lst and sub in lst:
                lst.remove(sub)
                if not lst:
                    del self._subs[key]
        logger.info("keryx subscriber detached: %s", key)

    def has_subscribers(self, platform: str, chat_id: str) -> bool:
        with self._lock:
            return bool(self._subs.get(self._key(platform, chat_id)))

    def native_recent(self, platform: str, chat_id: str, within: float = 5.0) -> bool:
        """A hook or forwarded frame was published under this key in the last ``within`` s."""
        at = self._native_at.get(self._key(platform, chat_id))
        return at is not None and time.monotonic() - at < within

    def publish_threadsafe(
        self, platform: str, chat_id: str, event: str, text: str | None,
        *, origin: str = "native",
    ) -> None:
        """Mirror one stream event to every subscriber. Never raises, never blocks.
        ``origin="follow"`` marks a follower's frame (follow.py); everything else is native."""
        key = self._key(platform, chat_id)
        with self._lock:
            subs = list(self._subs.get(key, ()))
            if origin != "follow" and subs:
                now = time.monotonic()
                self._native_at[key] = now
                if len(self._native_at) > 256:
                    self._native_at = {k: t for k, t in self._native_at.items() if now - t < 60.0}
        for sub in subs:
            try:
                sub.loop.call_soon_threadsafe(self._offer, sub.queue, (event, text))
            except Exception:
                # Subscriber's loop is gone — pruned when its handler exits.
                pass

    @staticmethod
    def _offer(
        queue: asyncio.Queue[tuple[str, str | None]],
        item: tuple[str, str | None],
    ) -> None:
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            logger.debug("keryx subscriber queue full; dropping %s", item[0])


def drain_coalesced(
    queue: asyncio.Queue[tuple[str, str | None]],
    first: tuple[str, str | None],
) -> tuple[list[tuple[str, str | None]], bool]:
    """Merge a burst of queued token deltas into as few frames as possible.

    Takes the item already pulled from ``queue`` (``first``) plus everything
    currently queued (non-blocking) and returns ``(frames, stop)``: an ordered
    list of ``(event, text)`` frames ready to write, and whether a ``stop`` was
    seen (the caller then closes the channel).

    Consecutive ``delta`` (or ``reasoning``) events are concatenated into a
    single frame; ``segment``/``stop`` boundaries flush the accumulator and pass
    through in order. Byte-exact — concatenation is associative — so the client's
    accumulated stream still matches the final committed message.
    """
    pending: list[tuple[str, str | None]] = [first]
    while True:
        try:
            pending.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            break

    frames: list[tuple[str, str | None]] = []
    buf: list[str] = []
    buf_event: str | None = None
    stop = False

    def _flush() -> None:
        nonlocal buf, buf_event
        if buf:
            frames.append((buf_event or "delta", "".join(buf)))
            buf = []
            buf_event = None

    for event, text in pending:
        if event in ("delta", "reasoning"):
            if buf_event not in (None, event):
                _flush()
            buf_event = event
            buf.append(text or "")
            continue
        _flush()
        frames.append((event, text))
        if event == "stop":
            stop = True
            break
    _flush()
    return frames, stop


# Process-wide singleton — the gateway hooks publish here, the SSE server
# subscribes here.
hub = KeryxStreamHub()
