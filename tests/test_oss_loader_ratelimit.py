"""Unit tests for oss_loader.ratelimit (TokenBucket)."""

import threading
import time

from oss_loader.ratelimit import TokenBucket


def _prime(bucket: TokenBucket, n: int = 10) -> None:
    """Drain the initial full bucket (100 KB at 100 KB/s) so sustained-rate
    assertions measure the refill rate, not the initial burst."""
    for _ in range(n):
        bucket.consume(10 * 1024)


class TestTokenBucket:
    def test_disabled(self):
        bucket = TokenBucket(0)
        t0 = time.monotonic()
        bucket.consume(10_000_000)  # instant, no limit
        assert time.monotonic() - t0 < 0.5

    def test_sustained_rate(self):
        # 100 KB/s; after priming, 200 KB takes ~2s
        bucket = TokenBucket(100 * 1024)
        _prime(bucket)
        t0 = time.monotonic()
        for _ in range(20):
            bucket.consume(10 * 1024)
        elapsed = time.monotonic() - t0
        assert elapsed >= 1.8, f"too fast: {elapsed:.2f}s"
        assert elapsed <= 3.5, f"too slow: {elapsed:.2f}s"

    def test_concurrent_consumption_shared_cap(self):
        # 4 threads sharing one primed 100 KB/s bucket: 200 KB total takes
        # ~2s WALL time. Per-stream throttling (each stream 100 KB/s)
        # would finish 200 KB in ~0.5s — this distinguishes shared cap.
        bucket = TokenBucket(100 * 1024)
        _prime(bucket)

        def worker():
            for _ in range(5):
                bucket.consume(10 * 1024)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        t0 = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        total = time.monotonic() - t0
        assert total >= 1.8, f"total too fast: {total:.2f}s (cap multiplied?)"
        assert total <= 3.5, f"total too slow: {total:.2f}s"


class TestLowRateSafety:
    """F-C: capacity >= one chunk even for tiny rates — no infinite spin."""

    def test_capacity_at_least_one_chunk(self):
        bucket = TokenBucket(1 * 1024)  # 1 KB/s ≪ 64 KB chunk
        assert bucket._capacity >= (1 << 16)
        # a single chunk consume must be satisfiable (tokens start full)
        bucket.consume(1 << 16)  # would hang forever before the fix
