"""F-B close-out: per-worker budget split uses the pool size, not groups."""

from oss_loader.sync import _per_worker_bwlimit


class TestPerWorkerBwlimit:
    def test_multi_group_pool_split(self):
        # 10240 KB/s, 270 groups, pool 16 → per-worker 640 (total = 10240)
        assert _per_worker_bwlimit(10240, 270, 16) == 640

    def test_single_group_gets_full_budget(self):
        assert _per_worker_bwlimit(10240, 1, 16) == 10240

    def test_zero_disabled(self):
        assert _per_worker_bwlimit(0, 270, 16) == 0
