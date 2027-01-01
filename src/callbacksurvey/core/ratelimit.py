"""In-process fixed-window rate limiter (P-09; AC-F001-020). Single-process scope for CP-01."""

from __future__ import annotations

import math

from callbacksurvey.core.clock import Clock


class RateLimiter:
    def __init__(self, per_minute: int, clock: Clock) -> None:
        self.per_minute, self.clock = per_minute, clock
        self._windows: dict[str, tuple[int, int]] = {}

    def check(self, key: str) -> int | None:
        """Return None if allowed, else seconds until the window resets (>= 1)."""
        now = self.clock.now().timestamp()
        window = int(now // 60)
        start, count = self._windows.get(key, (window, 0))
        if start != window:
            start, count = window, 0
        if count >= self.per_minute:
            self._windows[key] = (start, count)
            # Rounded up: a caller who waits exactly this long is in the next window. Rounding
            # down told people to try again up to a second early, and they were refused again.
            return max(1, math.ceil((window + 1) * 60 - now))
        self._windows[key] = (start, count + 1)
        if len(self._windows) > 10_000:
            self._windows = {k: v for k, v in self._windows.items() if v[0] == window}
        return None
