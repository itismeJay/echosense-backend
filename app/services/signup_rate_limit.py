"""In-process throttle for POST /auth/signup.

Every attempt counts, whether or not the school code was right, so codes cannot be
guessed quickly: at most SIGNUP_MAX_PER_IP per client IP and SIGNUP_MAX_PER_EMAIL per
email address in SIGNUP_WINDOW_SECONDS. Per process, like the login limiter.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Callable

from app.config import settings


class SignupRateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._attempts: dict[str, deque[float]] = {}

    @staticmethod
    def _keys(email: str, ip_address: str | None) -> list[tuple[str, int]]:
        account = "email:" + " ".join(str(email or "").strip().casefold().split())
        return [
            (account, settings.SIGNUP_MAX_PER_EMAIL),
            (f"ip:{ip_address or 'unknown'}", settings.SIGNUP_MAX_PER_IP),
        ]

    def hit(self, email: str, ip_address: str | None) -> int | None:
        """Count an attempt. Returns seconds to wait when over a limit (not counted), else None."""

        if not settings.SIGNUP_RATE_LIMIT_ENABLED:
            return None
        now = self._clock()
        window = settings.SIGNUP_WINDOW_SECONDS
        keys = self._keys(email, ip_address)
        with self._lock:
            waits = []
            for key, limit in keys:
                entries = self._attempts.setdefault(key, deque())
                while entries and now - entries[0] >= window:
                    entries.popleft()
                if len(entries) >= limit:
                    waits.append(window - (now - entries[len(entries) - limit]))
            if waits:
                return max(1, math.ceil(max(waits)))
            for key, _ in keys:
                self._attempts[key].append(now)
        return None

    def reset(self) -> None:
        with self._lock:
            self._attempts.clear()


signup_rate_limiter = SignupRateLimiter()
