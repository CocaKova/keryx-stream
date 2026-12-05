"""Rate-limited warnings: a failure that repeats is logged once per window, with a count.

Added in 0.9.0 (2026-11) after forwarded hook events failed silently for weeks: the forwarder
logged every failure at DEBUG, so a gateway that could not reach the hub left no trace at the
default log level. A warning per event would flood the log instead; one per window per kind,
saying how many were folded into it, is visible without being noise.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable


class RateLimitedLog:
    def __init__(self, logger: logging.Logger, interval_s: float = 60.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._logger, self.interval_s, self._clock = logger, interval_s, clock
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._folded: dict[str, int] = {}

    def warning(self, key: str, msg: str, *args) -> bool:
        """Log ``msg % args`` at WARNING unless ``key`` was logged within the window; returns
        whether it was logged. The next logged line says how many were folded since."""
        now = self._clock()
        with self._lock:
            last = self._last.get(key)
            if last is not None and now - last < self.interval_s:
                self._folded[key] = self._folded.get(key, 0) + 1
                return False
            self._last[key] = now
            folded = self._folded.pop(key, 0)
        if folded:
            msg = msg + " (%d more like this in the last %ds)"
            args = (*args, folded, int(self.interval_s))
        self._logger.warning(msg, *args)
        return True
