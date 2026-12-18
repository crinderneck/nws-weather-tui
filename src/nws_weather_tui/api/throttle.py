#!/usr/bin/env python3
"""
NWS Weather TUI — Request pacing and the shared rate-limit pause.
"""

from __future__ import annotations

import threading
import time
from typing import Any

# The NWS doesn't publish its rate limit, only that a refused request "may be
# retried after the limit clears (typically within 5 seconds)":
# https://www.weather.gov/documentation/services-web-api
RATE_LIMIT_WAIT_S = 5.0
MAX_RATE_LIMIT_WAIT_S = 60.0


def retry_after_s(response: Any) -> float:
    """Seconds to hold off after a 429: its Retry-After if that's a number,
    else the documented 5."""
    headers = getattr(response, "headers", None) or {}
    try:
        wait = float(headers.get("Retry-After"))
    except (TypeError, ValueError):
        return RATE_LIMIT_WAIT_S
    if not wait > 0:
        return RATE_LIMIT_WAIT_S
    return min(wait, MAX_RATE_LIMIT_WAIT_S)


class RateLimitHold:
    """Once any request is refused, every thread waits until the limit should
    have cleared, rather than each using up its retries against it."""

    def __init__(self) -> None:
        self._until = 0.0
        self._lock = threading.Lock()
        self._closed = threading.Event()

    def trip(self, seconds: float) -> None:
        with self._lock:
            self._until = max(self._until, time.monotonic() + seconds)

    def remaining(self) -> float:
        with self._lock:
            return max(0.0, self._until - time.monotonic())

    def wait(self) -> None:
        # Another thread may extend the hold meanwhile, so look again.
        while not self._closed.is_set():
            left = self.remaining()
            if left <= 0:
                return
            self._closed.wait(left)

    def close(self) -> None:
        """End every wait now, so quitting doesn't have to sit one out."""
        self._closed.set()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()


class Pacer:
    """Spaces request starts at least `interval` seconds apart, across threads."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self.interval
        if slot > now:
            time.sleep(slot - now)
