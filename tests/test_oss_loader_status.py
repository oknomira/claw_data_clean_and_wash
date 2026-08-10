

class TestDaemonStatus:
    def _config(self, tmp_path):
        from oss_loader.config import LoaderConfig
        return LoaderConfig(work_dir=tmp_path / "work", merged_dir=tmp_path / "merged")

    def test_no_heartbeat(self, tmp_path):
        from oss_loader.status import daemon_status
        ov = daemon_status(self._config(tmp_path))
        assert ov["heartbeat"]["alive"] is False
        assert ov["tasks"] == []
        assert ov["latest_merged"] is None

    def test_fresh_heartbeat_alive(self, tmp_path):
        from oss_loader.status import daemon_status
        cfg = self._config(tmp_path)
        (tmp_path / "work").mkdir(parents=True)
        (tmp_path / "work" / "daemon.heartbeat").write_text("2026-08-10T03:00:00", encoding="utf-8")
        ov = daemon_status(cfg)
        assert ov["heartbeat"]["alive"] is True
        assert ov["heartbeat"]["timestamp"] == "2026-08-10T03:00:00"

    def test_stale_heartbeat(self, tmp_path):
        from oss_loader.status import daemon_status
        cfg = self._config(tmp_path)
        (tmp_path / "work").mkdir(parents=True)
        import time as _t
        path = tmp_path / "work" / "daemon.heartbeat"
        path.write_text("x", encoding="utf-8")
        old = _t.time() - 600
        import os
        os.utime(path, (old, old))
        ov = daemon_status(cfg)
        assert ov["heartbeat"]["alive"] is False
        assert ov["heartbeat"]["age_seconds"] >= 600

    def test_running_tasks_and_scaffold(self, tmp_path):
        from oss_loader.status import daemon_status
        import json as _j
        cfg = self._config(tmp_path)
        work = tmp_path / "work"
        (work / "task_lock").mkdir(parents=True)
        (work / "reports").mkdir(parents=True)
        (work / "task_lock" / "download.lock").write_text(
            _j.dumps({"pid": 42, "start": __import__("time").time(), "token": "t", "task": "download"}),
            encoding="utf-8",
        )
        (work / "reports" / "scaffold_probe_20260810.json").write_text(
            _j.dumps({"probe": {"known": {"A": 1}, "unknown_templates": {"x": 1}}}),
            encoding="utf-8",
        )
        (work / "scaffolds_extra.json").write_text(
            _j.dumps({"scaffolds": [{"name": "ZCode", "patterns": ["You are ZCode"]}]}),
            encoding="utf-8",
        )
        (tmp_path / "merged").mkdir(parents=True)
        (tmp_path / "merged" / "20260809.jsonl").write_text("{}\n", encoding="utf-8")
        ov = daemon_status(cfg)
        assert ov["tasks"][0]["task"] == "download"
        assert ov["tasks"][0]["pid"] == 42
        assert ov["scaffold"]["probe_report"]["known"] == 1
        assert ov["scaffold"]["extra_scaffolds"] == 1
        assert ov["latest_merged"] == "20260809"


class TestStaleLock:
    def test_lock_beyond_ttl_marked_stale(self, tmp_path):
        from oss_loader.status import daemon_status
        import json as _j
        import os, time as _t
        cfg = TestDaemonStatus()._config(tmp_path)
        work = tmp_path / "work"
        (work / "task_lock").mkdir(parents=True)
        lock = work / "task_lock" / "merge.lock"  # TTL 3h
        lock.write_text(_j.dumps({"pid": 1, "start": _t.time() - 4 * 3600, "token": "t", "task": "merge"}),
                        encoding="utf-8")
        ov = daemon_status(cfg)
        assert ov["tasks"][0]["stale"] is True
        assert ov["tasks"][0]["age_minutes"] >= 240

    def test_fresh_lock_not_stale(self, tmp_path):
        from oss_loader.status import daemon_status
        import json as _j
        import time as _t
        cfg = TestDaemonStatus()._config(tmp_path)
        work = tmp_path / "work"
        (work / "task_lock").mkdir(parents=True)
        (work / "task_lock" / "download.lock").write_text(
            _j.dumps({"pid": 1, "start": _t.time() - 60, "token": "t", "task": "download"}),
            encoding="utf-8",
        )
        ov = daemon_status(cfg)
        assert ov["tasks"][0]["stale"] is False
