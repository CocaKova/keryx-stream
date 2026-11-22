"""Follow a session this process does not run: a read-only viewer on the gateway's own socket.

Why (0.9.0, 2026-11). On Hermes 0.23 a ``hermes chat -q`` one-shot, a cron job and a second
client's chat all run their turns INSIDE the long-running gateway process, while this plugin's
hub (the SSE port) is bound by whichever process loaded it first, usually the dashboard. The
gateway's copy of the plugin forwards its hook events over ``POST /keryx/publish``
(forwarder.py), but that path proved fragile: when it fails, the phone gets nothing. Hermes
itself already offers a supported way to watch a live session from outside: a second client
attaches to the gateway's WebSocket, exactly like ``hermes gateway attach`` / a Desktop window
does, and reads the session's event stream.

So when a subscriber opens ``GET /keryx/stream?platform=local&chat_id=<stored id>`` (and,
optionally, ``&profile=<name>``), the hub-owning process runs ONE follower per session that:

1. mints a single-use local attach ticket in-process
   (``hermes_cli.gateway_runtime_attach.attach_gateway(home, start=False)``: discovery only, it
   never starts a gateway) and dials ``/api/ws`` with the ticket subprotocol
   (``hermes_cli.gateway_client.gateway_ws_target``);
2. polls ``session.active_list`` until the session has a turn in flight (``starting`` /
   ``working`` / ``waiting``), so an idle session is never opened just because a phone looks at it;
3. joins as an extra viewer with ``session.resume {session_id, omit_messages: true}`` (the
   gateway attaches viewers alongside the clients already there, it never takes a session over),
   replays the running turn from its ``message.start`` with ``session.events.since``, then
   translates the live events into the hub's existing frames (``start`` / ``delta`` /
   ``reasoning`` / ``segment`` / ``interim`` / ``tool`` / ``status`` / ``usage`` / ``stop``);
4. leaves with ``session.detach`` (no ``end_reason``: a viewer leaving, never a close) when the
   turn completes, then goes back to step 2 on a fresh connection, and stops altogether a short
   while after the last subscriber hangs up.

Strictly read-only: :data:`READ_ONLY_METHODS` is the whole vocabulary, enforced in
:meth:`_GatewayConn.rpc`. Questions the gateway asks its viewers (approvals, clarify) are never
answered from here; the client that started the turn answers them.

Frames from the plugin's own hooks win: while a session's key has had a hook/forwarded frame in
the last few seconds (``hub.native_recent``), the follower publishes nothing for it, so a repaired
forwarder and a follower never paint a turn twice.

Hermes coupling is kept to the two imports in :func:`mint_target`; :func:`supported` checks them
so ``/keryx/health`` only advertises ``stream.follow`` where they resolve.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .frames import clip, diff_counts, status_frame, tool_end_frame, tool_start_frame
from .ratelog import RateLimitedLog

logger = logging.getLogger("keryx_stream.follow")

#: Every gateway method a follower may call. Anything else is refused before it reaches the wire.
READ_ONLY_METHODS = frozenset({"session.active_list", "session.resume", "session.events.since",
                               "session.detach"})
#: ``session.active_list`` statuses that mean a turn is in flight (gateway/session_active_list.py).
LIVE_STATUSES = frozenset({"starting", "working", "waiting"})
GATEWAY_WS_PROTOCOL = "hermes-gateway-v1"
#: Platform key the gateway's local adapter streams under (agent/stream_delivery.py: surface "local").
FOLLOW_PLATFORM = "local"

POLL_S = 2.0            # liveness poll while the session is idle
LINGER_S = 20.0         # keep following this long after the last subscriber leaves (the app
                        # re-subscribes per turn; one-turn SSE channels must not thrash the socket)
QUIET_CHECK_S = 60.0    # no frame for this long mid-turn: re-check the turn is still running
RPC_TIMEOUT_S = 15.0
NATIVE_WINDOW_S = 5.0   # hook/forwarded frames this recent mean the native path is serving the key
_RETRY_MAX_S = 30.0
_EVENT_QUEUE_MAX = 4096
_MAX_MSG = 8 * 1024 * 1024

_warn = RateLimitedLog(logger, interval_s=60.0)


# --- Hermes coupling -------------------------------------------------------------------------

def supported() -> bool:
    """The attach helpers this follower needs exist in the running Hermes."""
    try:
        from hermes_cli.gateway_client import gateway_ws_target  # noqa: F401
        from hermes_cli.gateway_runtime_attach import attach_gateway  # noqa: F401
        return True
    except Exception:
        return False


def profile_home(profile: str):
    """HERMES_HOME of ``profile`` ("" = this process's own home), or None for an unknown name."""
    try:
        if not profile:
            from hermes_constants import get_hermes_home
            return get_hermes_home()
        from hermes_cli.profiles import get_profile_dir
        home = get_profile_dir(profile)
        return home if home.is_dir() else None
    except Exception:
        return None


def mint_target(profile: str) -> tuple[str, list[str]] | None:
    """``(ws url, subprotocols)`` with a fresh single-use ticket for the gateway serving
    ``profile``, or None when no gateway serves it. Blocking (control socket): run in a thread.
    The ticket is a credential: it is never logged."""
    home = profile_home(profile)
    if home is None:
        _warn.warning(f"profile:{profile}", "keryx-stream: follow: unknown profile %r", profile)
        return None
    from hermes_cli.gateway_client import gateway_ws_target
    from hermes_cli.gateway_runtime_attach import attach_gateway
    # start=False: discovery only. A follower must never be the reason a gateway starts.
    attached = attach_gateway(home, start=False, timeout=5.0)
    if attached.ticket is None:
        receipt = attached.receipt
        _warn.warning(f"gateway:{profile}", "keryx-stream: follow: no gateway to attach to for "
                      "profile %r (%s: %s)", profile or "default", getattr(receipt, "state", "?"),
                      getattr(receipt, "reason_code", None) or "not ready")
        return None
    url, protocols = gateway_ws_target(attached.receipt.endpoint, attached.ticket)
    return url, list(protocols)


async def _default_dial(profile: str) -> tuple[str, list[str]] | None:
    return await asyncio.to_thread(mint_target, profile)


# --- translation: gateway events -> hub frames -------------------------------------------------

#: The ``start`` frame's text when a follower opens a turn. A follower replays the turn from its
#: ``message.start`` each time it attaches, so a client that sees this marker starts the turn's
#: live view over instead of appending to it. The hooks' own ``start`` (one per API call) carries
#: no text and must not reset anything.
START_MARKER = "follow"


def _squash(text: str) -> str:
    return " ".join(str(text or "").split())


class EventTranslator:
    """One turn's gateway events (tui_gateway/contracts/events.py) as hub ``(event, text)`` frames,
    in the vocabulary turns.py publishes for the plugin's own hooks. Pure; one per followed turn."""

    def __init__(self) -> None:
        self.started = False
        self.done = False
        self._run_text: list[str] = []   # reply text since the last segment boundary
        self._reasoning_seen = False
        self._usage: dict | None = None

    def feed(self, event_type: str, payload: Any) -> list[tuple[str, str | None]]:
        if self.done:
            return []
        p = payload if isinstance(payload, dict) else {}
        out: list[tuple[str, str | None]] = []
        if event_type == "message.start":
            if not self.started:
                self.started = True
                out.append(("start", START_MARKER))
            return out
        if not self.started:
            # Joined mid-turn with no replayable message.start: still a turn in flight.
            self.started = True
            out.append(("start", START_MARKER))
        if event_type == "message.delta":
            text = p.get("text")
            if text is None:
                # The reply-segment boundary the gateway sends before tool lines.
                if self._run_text:
                    out.append(("segment", None))
                    self._run_text = []
            elif isinstance(text, str) and text:
                self._run_text.append(text)
                out.append(("delta", text))
        elif event_type in ("reasoning.delta", "reasoning.available"):
            text = p.get("text")
            # reasoning.available is the whole block from a non-streaming provider: only when no
            # delta already carried it.
            if isinstance(text, str) and text and (event_type == "reasoning.delta" or not self._reasoning_seen):
                self._reasoning_seen = True
                out.append(("reasoning", text))
        elif event_type == "message.interim":
            text = p.get("text")
            if isinstance(text, str) and text.strip() and not p.get("already_streamed"):
                streamed = _squash("".join(self._run_text))
                if not (streamed and streamed.startswith(_squash(text))):
                    out.append(("interim", text))
        elif event_type == "tool.start":
            name = p.get("name") or p.get("tool_name")
            # The gateway's own one-line preview (build_tool_preview) reads better on a phone
            # than a raw args dict; the args are the fallback, as the hooks send them.
            args = p.get("context") or p.get("preview") or p.get("args") or ""
            out += self._close_run()
            out.append(("tool", json.dumps(tool_start_frame(name, args))))
        elif event_type == "tool.complete":
            out += self._tool_complete(p)
        elif event_type == "status.update":
            kind = str(p.get("kind") or "")
            if kind in ("compacting", "lifecycle", "warning", "ready"):
                out.append(("status", json.dumps(status_frame(kind, p.get("text") or ""))))
        elif event_type == "session.usage":
            usage = p.get("usage")
            if isinstance(usage, dict):
                self._usage = usage
        elif event_type == "message.complete":
            out += self._complete(p)
        # thinking.delta is deliberately dropped: on the gateway it carries the spinner and wait
        # notices (gateway/local_viewer_events.py), not model reasoning; tool.generating,
        # agent.print, subagent.* and the rest have no frame in this vocabulary yet.
        return out

    def _close_run(self) -> list[tuple[str, str | None]]:
        if self._run_text:
            self._run_text = []
            return [("segment", None)]
        return []

    def _tool_complete(self, p: dict) -> list[tuple[str, str | None]]:
        name = p.get("name") or p.get("tool_name")
        result = p.get("result_text") if p.get("result_text") else p.get("result")
        if result is not None and not isinstance(result, str):
            result = json.dumps(result, default=str)
        try:
            ms = int(float(p.get("duration_s") or 0) * 1000)
        except (TypeError, ValueError):
            ms = 0
        is_error = bool(p.get("is_error"))
        out = [("tool", json.dumps(tool_end_frame(
            name, result=result, status="error" if is_error else "ok", duration_ms=ms,
            error_message=(clip(result, 200) if is_error else None))))]
        diff = p.get("inline_diff")
        if isinstance(diff, str) and diff.strip():
            from .frames import DIFF_MAX
            added, removed = diff_counts(diff)
            out.append(("tool", json.dumps({
                "phase": "diff", "name": str(name or "tool"), "added": added, "removed": removed,
                "diff": clip(diff, DIFF_MAX), "truncated": len(diff) > DIFF_MAX})))
        return out

    def _complete(self, p: dict) -> list[tuple[str, str | None]]:
        self.done = True
        out: list[tuple[str, str | None]] = []
        reasoning = p.get("reasoning")
        if isinstance(reasoning, str) and reasoning.strip() and not self._reasoning_seen:
            out.append(("reasoning", reasoning))
        usage = p.get("usage") if isinstance(p.get("usage"), dict) else self._usage
        frame = usage_frame(usage)
        if frame is not None:
            out.append(("usage", frame))   # usage BEFORE stop: the subscriber hangs up at stop
        text = p.get("text")
        out.append(("stop", text if isinstance(text, str) else None))
        return out


def usage_frame(usage: dict | None) -> str | None:
    """turns.py's ``{"used", "max", "model"}`` from the gateway's Usage block, when both are known."""
    if not isinstance(usage, dict):
        return None
    try:
        used, cmax = int(usage.get("context_used") or 0), int(usage.get("context_max") or 0)
    except (TypeError, ValueError):
        return None
    if used <= 0 or cmax <= 0:
        return None
    return json.dumps({"used": used, "max": cmax, "model": str(usage.get("model") or "")})


# --- the gateway socket ------------------------------------------------------------------------

class GatewayClosed(ConnectionError):
    pass


class _GatewayConn:
    """A JSON-RPC client on the gateway's ``/api/ws``, restricted to :data:`READ_ONLY_METHODS`."""

    def __init__(self, session, ws) -> None:
        self._session, self._ws = session, ws
        self._pending: dict[int, asyncio.Future] = {}
        self._seq = 0
        self.events: asyncio.Queue = asyncio.Queue(maxsize=_EVENT_QUEUE_MAX)
        self._reader = asyncio.ensure_future(self._read())

    @classmethod
    async def open(cls, url: str, protocols: list[str]) -> _GatewayConn:
        import aiohttp
        # Loopback peer: never through an HTTP(S) proxy (trust_env stays False).
        session = aiohttp.ClientSession()
        try:
            ws = await session.ws_connect(url, protocols=protocols, max_msg_size=_MAX_MSG,
                                          heartbeat=30.0, timeout=aiohttp.ClientWSTimeout(ws_close=5.0))
        except BaseException:
            await session.close()
            raise
        if ws.protocol != GATEWAY_WS_PROTOCOL:
            await ws.close()
            await session.close()
            raise GatewayClosed(f"gateway protocol mismatch ({ws.protocol!r})")
        return cls(session, ws)

    async def _read(self) -> None:
        import aiohttp
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                        break
                    continue
                try:
                    frame = json.loads(msg.data)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                rid = frame.get("id")
                future = self._pending.get(rid) if isinstance(rid, int) else None
                if future is not None and "method" not in frame:
                    if not future.done():
                        if "error" in frame:
                            future.set_exception(GatewayRPCError(frame.get("error")))
                        else:
                            future.set_result(frame.get("result") or {})
                elif frame.get("method") == "event" and "id" not in frame:
                    self._offer(frame.get("params") or {})
                # A server->client request (string id + method: approval, clarify, sudo) is
                # deliberately left unanswered: the client that owns the turn answers it.
        except Exception:
            logger.debug("keryx-stream: follow: reader ended", exc_info=True)
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(GatewayClosed("gateway socket closed"))
            self._offer(None)  # the end marker

    def _offer(self, item) -> None:
        try:
            self.events.put_nowait(item)
        except asyncio.QueueFull:
            # Drop the oldest, never block the reader (a stalled hub must not stall the socket).
            try:
                self.events.get_nowait()
                self.events.put_nowait(item)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass

    async def rpc(self, method: str, params: dict, timeout: float = RPC_TIMEOUT_S) -> dict:
        if method not in READ_ONLY_METHODS:
            raise PermissionError(f"keryx-stream follower is read-only; refused {method!r}")
        if self._reader.done():
            raise GatewayClosed("gateway socket closed")
        self._seq += 1
        rid = self._seq
        future = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        try:
            await self._ws.send_str(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}))
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(rid, None)

    async def next_event(self, timeout: float):
        """The next event's params, ``None`` once the socket closed; TimeoutError when quiet."""
        item = await asyncio.wait_for(self.events.get(), timeout)
        if item is None:
            raise GatewayClosed("gateway socket closed")
        return item

    async def close(self) -> None:
        self._reader.cancel()
        try:
            await self._ws.close()
        except Exception:
            pass
        try:
            await self._session.close()
        except Exception:
            pass


class GatewayRPCError(RuntimeError):
    def __init__(self, error) -> None:
        error = error if isinstance(error, dict) else {}
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        self.reason = str(data.get("reason") or error.get("message") or "request_failed")[:80]
        super().__init__(self.reason)


# --- one follower per session --------------------------------------------------------------------

Publish = Callable[[str, str, str, "str | None"], None]
Dial = Callable[[str], Awaitable["tuple[str, list[str]] | None"]]


class Follower:
    """Watches one ``(profile, stored session id)`` and publishes its turns under
    ``(FOLLOW_PLATFORM, chat_id)`` while it has subscribers."""

    def __init__(self, profile: str, chat_id: str, *, publish: Publish, dial: Dial,
                 native_recent: Callable[[str, str], bool] = lambda platform, chat_id: False,
                 poll_s: float = POLL_S, quiet_check_s: float = QUIET_CHECK_S) -> None:
        self.profile, self.chat_id = profile, chat_id
        self._publish, self._dial, self._native_recent = publish, dial, native_recent
        self.poll_s, self.quiet_check_s = poll_s, quiet_check_s
        self._stop = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.turns_followed = 0

    def start(self) -> asyncio.Task:
        self.task = asyncio.ensure_future(self.run())
        return self.task

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def _emit(self, frames: list[tuple[str, str | None]]) -> None:
        if not frames or self._native_recent(FOLLOW_PLATFORM, self.chat_id):
            return
        for event, text in frames:
            try:
                self._publish(FOLLOW_PLATFORM, self.chat_id, event, text)
            except Exception:
                logger.warning("keryx-stream: follow: publish failed", exc_info=True)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def run(self) -> None:
        logger.info("keryx-stream: follow: watching %s (profile %s)", self.chat_id, self.profile or "default")
        backoff = 1.0
        try:
            while not self.stopping:
                try:
                    followed = await self._cycle()
                    backoff = 1.0
                    if not followed:
                        await self._sleep(self.poll_s)
                except (asyncio.CancelledError, KeyboardInterrupt):
                    raise
                except Exception as exc:
                    _warn.warning(f"cycle:{self.chat_id}", "keryx-stream: follow: %s: %s (%s); retrying",
                                  self.chat_id, type(exc).__name__, exc)
                    await self._sleep(backoff)
                    backoff = min(_RETRY_MAX_S, backoff * 2)
        finally:
            logger.info("keryx-stream: follow: stopped watching %s", self.chat_id)

    async def _cycle(self) -> bool:
        """One connection: wait for a live turn, follow it, leave. True when a turn was followed
        (reconnect at once for the next); False when the connection ended without one."""
        target = await self._dial(self.profile)
        if target is None:
            await self._sleep(max(self.poll_s, 10.0))
            return False
        conn = await _GatewayConn.open(*target)
        try:
            while not self.stopping:
                if await self._is_live(conn):
                    await self._follow(conn)
                    return True
                await self._sleep(self.poll_s)
            return False
        finally:
            await conn.close()

    async def _is_live(self, conn: _GatewayConn) -> bool:
        rows = (await conn.rpc("session.active_list", {})).get("sessions") or []
        for row in rows:
            if isinstance(row, dict) and self.chat_id in (row.get("id"), row.get("session_key")):
                return str(row.get("status") or "") in LIVE_STATUSES
        return False

    async def _follow(self, conn: _GatewayConn) -> None:
        resumed = await conn.rpc("session.resume", {"session_id": self.chat_id, "omit_messages": True})
        canon = str(resumed.get("session_id") or self.chat_id)
        subscription = str(resumed.get("subscription_id") or "")
        epoch = resumed.get("replay_epoch")
        attached_at = int(resumed.get("last_sequence") or 0)
        translator = EventTranslator()
        applied = 0
        try:
            if not resumed.get("running"):
                return  # it finished between the poll and the attach: the app's rehydrate has it
            self.turns_followed += 1
            logger.info("keryx-stream: follow: attached to the running turn of %s", self.chat_id)
            replay = await self._replay(conn, canon, epoch, attached_at)
            for frame in replay:
                self._emit(translator.feed(str(frame.get("type") or ""), frame.get("payload")))
                applied = max(applied, int(frame.get("seq") or 0))
            applied = max(applied, attached_at)
            quiet_since = time.monotonic()
            while not translator.done and not self.stopping:
                try:
                    params = await conn.next_event(timeout=min(self.poll_s * 5, self.quiet_check_s))
                except asyncio.TimeoutError:
                    if time.monotonic() - quiet_since >= self.quiet_check_s:
                        quiet_since = time.monotonic()
                        if not await self._is_live(conn):
                            # Ended without a message.complete we saw (dropped frame, crash):
                            # close the subscriber's turn so its rehydrate takes over.
                            self._emit([("stop", None)])
                            return
                    continue
                if params.get("session_id") not in (canon, self.chat_id):
                    continue
                seq = params.get("seq")
                if isinstance(seq, int) and seq <= applied and params.get("replay_epoch", epoch) == epoch:
                    continue  # already applied from the replay
                if isinstance(seq, int):
                    applied = max(applied, seq)
                quiet_since = time.monotonic()
                self._emit(translator.feed(str(params.get("type") or ""), params.get("payload")))
        finally:
            if subscription:
                try:
                    # No end_reason: this viewer leaving, never closing the conversation.
                    await conn.rpc("session.detach", {"session_id": canon, "subscription_id": subscription},
                                   timeout=5.0)
                except Exception:
                    logger.info("keryx-stream: follow: detach from %s did not answer", self.chat_id)

    async def _replay(self, conn: _GatewayConn, canon: str, epoch, upto: int) -> list[dict]:
        """The running turn's frames up to the attach point, from its ``message.start``; [] when the
        replay ring no longer holds them (the follower then joins mid-turn)."""
        if not epoch or upto <= 0:
            return []
        try:
            answer = await conn.rpc("session.events.since",
                                    {"session_id": canon, "last_seen": 0, "replay_epoch": epoch})
        except GatewayRPCError as exc:
            logger.info("keryx-stream: follow: no replay for %s (%s)", self.chat_id, exc.reason)
            return []
        if answer.get("snapshot_required") or answer.get("truncated"):
            return []
        frames = [f for f in (answer.get("events") or [])
                  if isinstance(f, dict) and isinstance(f.get("seq"), int) and f["seq"] <= upto]
        starts = [i for i, f in enumerate(frames) if f.get("type") == "message.start"]
        if not starts:
            return []
        tail = frames[starts[-1]:]
        if any(f.get("type") == "message.complete" for f in tail):
            return []  # that turn already ended; a new one has not published its start yet
        return tail


class FollowManager:
    """Reference-counted followers keyed by ``(profile, chat_id)``; lives on the SSE server's loop."""

    def __init__(self, *, publish: Publish, dial: Dial = _default_dial,
                 native_recent: Callable[[str, str], bool] = lambda platform, chat_id: False,
                 linger_s: float = LINGER_S, follower_kwargs: dict | None = None) -> None:
        self._publish, self._dial, self._native_recent = publish, dial, native_recent
        self.linger_s = linger_s
        self._follower_kwargs = follower_kwargs or {}
        self._followers: dict[tuple[str, str], Follower] = {}
        self._refs: dict[tuple[str, str], int] = {}
        self._linger: dict[tuple[str, str], asyncio.TimerHandle] = {}

    def active(self) -> list[tuple[str, str]]:
        return [key for key, f in self._followers.items() if not f.stopping]

    def attach(self, chat_id: str, profile: str = "") -> tuple[str, str] | None:
        """A subscriber arrived for ``chat_id``. Never raises: a follower is a bonus, the hub
        subscription works without it."""
        try:
            key = (str(profile or "").strip(), str(chat_id).strip())
            if not key[1]:
                return None
            self._refs[key] = self._refs.get(key, 0) + 1
            pending = self._linger.pop(key, None)
            if pending is not None:
                pending.cancel()
            follower = self._followers.get(key)
            if follower is None or follower.stopping or (follower.task is not None and follower.task.done()):
                follower = Follower(key[0], key[1], publish=self._publish, dial=self._dial,
                                    native_recent=self._native_recent, **self._follower_kwargs)
                self._followers[key] = follower
                follower.start()
            return key
        except Exception:
            logger.warning("keryx-stream: follow: could not start a follower", exc_info=True)
            return None

    def detach(self, key: tuple[str, str] | None) -> None:
        if key is None:
            return
        try:
            left = self._refs.get(key, 0) - 1
            if left > 0:
                self._refs[key] = left
                return
            self._refs.pop(key, None)
            if key in self._followers and key not in self._linger:
                self._linger[key] = asyncio.get_running_loop().call_later(self.linger_s, self._expire, key)
        except Exception:
            logger.warning("keryx-stream: follow: detach failed", exc_info=True)

    def _expire(self, key: tuple[str, str]) -> None:
        self._linger.pop(key, None)
        if self._refs.get(key):
            return
        follower = self._followers.pop(key, None)
        if follower is not None:
            follower.stop()

    async def close(self) -> None:
        for handle in self._linger.values():
            handle.cancel()
        self._linger.clear()
        followers = list(self._followers.values())
        self._followers.clear()
        for follower in followers:
            follower.stop()
        tasks = [f.task for f in followers if f.task is not None]
        if tasks:
            await asyncio.wait(tasks, timeout=5.0)
