"""Token bucket rate limiter, shared across download worker threads.

The TOS downloader must respect the deployment environment's bandwidth
budget: a single total cap across all concurrent streams (per-stream
throttling would multiply the cap by the concurrency). One TokenBucket is
created per download run and every worker consumes bytes from it before
writing.
"""
from __future__ import annotations

import threading
import time

# A single consume() call asks for one download chunk (1<<16 bytes);
# capacity must be >= that or tokens >= n can never hold for slow rates
# and the worker spins forever (review F-C).
MIN_CAPACITY = 1 << 16


class TokenBucket:
    """Thread-safe token bucket (continuous refill).

    rate_bytes_per_sec <= 0 disables limiting. Capacity is decoupled from
    the rate (at least one chunk) so even a tiny rate can always satisfy
    one consume().
    """

    def __init__(self, rate_bytes_per_sec: float) -> None:
        self._rate = float(rate_bytes_per_sec)
        self._capacity = max(self._rate, MIN_CAPACITY)
        self._tokens = self._capacity
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def consume(self, n: int) -> None:
        """Block until n bytes of quota are available (no-op when disabled)."""
        if self._rate <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self._capacity, self._tokens + (now - self._last) * self._rate)
                self._last = now
                if self._tokens >= n:
                    self._tokens -= n
                    return
                deficit = n - self._tokens
            time.sleep(deficit / self._rate)
