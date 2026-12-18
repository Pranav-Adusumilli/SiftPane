"""Zero-Redis in-memory sliding-window rate limiter."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional

from fastapi import Request


@dataclass(frozen=True)
class RateLimitRule:
    """Defines maximum allowed requests over a sliding time window."""

    max_requests: int
    window_seconds: int


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by (bucket, client_id)."""

    def __init__(self, max_tracked_keys: int = 4096) -> None:
        self._lock = threading.Lock()
        self._events: dict[tuple[str, str], Deque[float]] = {}
        self._max_tracked_keys = max(64, max_tracked_keys)

    def check_and_record(
        self,
        bucket: str,
        client_id: str,
        rule: RateLimitRule,
        now: Optional[float] = None,
    ) -> tuple[bool, int]:
        """Check whether the request fits inside the sliding window and record it if allowed.

        Returns:
            (allowed, retry_after_seconds): retry_after_seconds is 0 when allowed.
        """
        if rule.max_requests <= 0 or rule.window_seconds <= 0:
            return True, 0

        ts = time.monotonic() if now is None else now
        cutoff = ts - float(rule.window_seconds)
        key = (bucket, client_id or "unknown")

        with self._lock:
            dq = self._events.get(key)
            if dq is None:
                if len(self._events) >= self._max_tracked_keys:
                    self._prune_expired_locked(ts)
                dq = deque()
                self._events[key] = dq

            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= rule.max_requests:
                oldest = dq[0]
                retry_after = max(1, math.ceil((oldest + float(rule.window_seconds)) - ts))
                return False, retry_after

            dq.append(ts)
            return True, 0

    def _prune_expired_locked(self, now: float) -> None:
        """Evict empty/stale buckets to keep memory bounded."""
        stale_keys = [
            key for key, dq in self._events.items() if not dq or (now - dq[-1]) > 3600.0
        ]
        for key in stale_keys:
            del self._events[key]
        if len(self._events) >= self._max_tracked_keys:
            # Drop oldest 25% keys if still full under heavy distinct-IP load.
            drop_count = max(1, len(self._events) // 4)
            for key in list(self._events.keys())[:drop_count]:
                del self._events[key]

    def clear(self) -> None:
        """Reset all tracked windows (useful in isolated tests)."""
        with self._lock:
            self._events.clear()


def extract_client_ip(request: Request) -> str:
    """Return direct client host IP without trusting spoofable forwarding headers."""
    if request.client and request.client.host:
        return str(request.client.host).strip() or "unknown"
    return "unknown"
