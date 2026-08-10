"""Unit tests for oss_loader.daemon (scheduler decision logic)."""

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from oss_loader.config import LoaderConfig
from oss_loader.daemon import PipelineDaemon, _next_hhmm

BJ = ZoneInfo("Asia/Shanghai")


def _daemon(tmp_path: Path, **kwargs) -> PipelineDaemon:
    config = LoaderConfig(work_dir=tmp_path / "work", merged_dir=tmp_path / "merged")
    return PipelineDaemon(config, **kwargs)


def _bj(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=BJ)


class TestNextHhmm:
    def test_later_today(self):
        now = _bj(2026, 8, 7, 10, 0)
        assert _next_hhmm(now, "13:30") == _bj(2026, 8, 7, 13, 30)

    def test_past_today_rolls_to_tomorrow(self):
        now = _bj(2026, 8, 7, 10, 0)
        assert _next_hhmm(now, "01:30") == _bj(2026, 8, 8, 1, 30)


class TestIsDue:
    def test_first_time_after_time_due(self, tmp_path):
        d = _daemon(tmp_path)
        assert d._is_due(_bj(2026, 8, 7, 2, 0), "01:30", None)

    def test_not_due_before_time(self, tmp_path):
        d = _daemon(tmp_path)
        assert not d._is_due(_bj(2026, 8, 7, 10, 0), "13:30", None)

    def test_already_run_recently_not_due(self, tmp_path):
        d = _daemon(tmp_path)
        now = _bj(2026, 8, 7, 2, 0)
        last = now - timedelta(hours=1)
        assert not d._is_due(now, "01:30", last)

    def test_run_yesterday_is_due_again(self, tmp_path):
        d = _daemon(tmp_path)
        now = _bj(2026, 8, 7, 2, 0)
        last = now - timedelta(hours=25)
        assert d._is_due(now, "01:30", last)


class TestTick:
    def test_download_runs_and_updates_last(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path, download_interval_min=30)
        calls = []

        def fake_download():
            calls.append("download")

        monkeypatch.setattr(d, "_run_download", fake_download)
        d._tick(_bj(2026, 8, 7, 10, 0))
        assert calls == ["download"]
        assert d._last_download == _bj(2026, 8, 7, 10, 0)

    def test_download_skipped_within_interval(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path, download_interval_min=30)
        calls = []
        monkeypatch.setattr(d, "_run_download", lambda: calls.append("download"))
        d._last_download = _bj(2026, 8, 7, 10, 10)
        d._tick(_bj(2026, 8, 7, 10, 20))
        assert calls == []

    def test_merge_full_at_0130(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        merges = []
        monkeypatch.setattr(
            d, "_run_merge",
            lambda date_str, archive: merges.append((date_str, archive)),
        )
        # 08-07 02:00 Beijing → full merge of 08-06 with archive
        d._tick(_bj(2026, 8, 7, 2, 0))
        assert merges == [("20260806", True)]
        assert d._last_merge_full == _bj(2026, 8, 7, 2, 0)

    def test_merge_half_disabled_by_default(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        merges = []
        monkeypatch.setattr(
            d, "_run_merge",
            lambda date_str, archive: merges.append((date_str, archive)),
        )
        # fresh daemon started after 01:30 → catches up the FULL merge of
        # yesterday (late-start semantics); half merge never runs
        d._tick(_bj(2026, 8, 7, 14, 0))
        assert merges == [("20260806", True)]

    def test_merge_full_not_rerun_same_day(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        merges = []
        monkeypatch.setattr(d, "_run_merge", lambda date_str, archive: merges.append(date_str))
        d._last_merge_full = _bj(2026, 8, 7, 2, 0)  # already ran this morning
        d._tick(_bj(2026, 8, 7, 14, 0))
        assert merges == []

    def test_merge_half_enabled(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path, merge_half=True)
        merges = []
        monkeypatch.setattr(
            d, "_run_merge",
            lambda date_str, archive: merges.append((date_str, archive)),
        )
        d._tick(_bj(2026, 8, 7, 14, 0))
        assert ("20260807", False) in merges  # today, no archive

    def test_sync_after_merge(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path, rsync_target="user@host:/data")
        syncs = []

        def fake_merge(date_str, archive):
            d._last_sync_ok = True

        monkeypatch.setattr(d, "_run_merge", fake_merge)
        monkeypatch.setattr(d, "_run_sync", lambda: syncs.append(1))
        d._tick(_bj(2026, 8, 7, 2, 0))
        assert syncs == [1]


class TestInitAndProbe:
    def test_needs_init_empty_merged(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        monkeypatch.setattr(d, "_pending_init_dates", lambda: ["20260730"])
        assert d._needs_init() is True

    def test_needs_init_false_with_no_pending(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        monkeypatch.setattr(d, "_pending_init_dates", lambda: [])
        assert d._needs_init() is False

    def test_probe_runs_after_merge_success(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        calls = []
        monkeypatch.setattr(d, "_run_merge", lambda date_str, archive: setattr(d, "_last_sync_ok", True))
        monkeypatch.setattr(d, "_run_probe", lambda: calls.append("probe"))
        d._tick(_bj(2026, 8, 7, 2, 0))  # full merge at 01:30 succeeded
        assert calls == ["probe"]
        assert d._last_probe == _bj(2026, 8, 7, 2, 0)

    def test_probe_not_run_when_merge_fails(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        calls = []
        monkeypatch.setattr(d, "_run_merge", lambda date_str, archive: setattr(d, "_last_sync_ok", False))
        monkeypatch.setattr(d, "_run_probe", lambda: calls.append("probe"))
        d._tick(_bj(2026, 8, 7, 2, 0))
        assert calls == []

    def test_probe_not_rerun_same_day(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        calls = []
        monkeypatch.setattr(d, "_run_merge", lambda date_str, archive: setattr(d, "_last_sync_ok", True))
        monkeypatch.setattr(d, "_run_probe", lambda: calls.append("probe"))
        d._last_merge_full = _bj(2026, 8, 7, 2, 0)  # already merged this morning
        d._tick(_bj(2026, 8, 7, 12, 0))
        assert calls == []


class TestInitBackfill:
    """F1: init must backfill EVERY pending date, not stop after one."""

    def test_backfills_all_pending_dates(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        merges = []
        monkeypatch.setattr(d, "_pending_init_dates",
                            lambda: ["20260730", "20260731", "20260801"])
        monkeypatch.setattr(d, "_run_merge",
                            lambda date_str, archive: merges.append((date_str, archive)))
        d._run_init()
        assert merges == [("20260730", True), ("20260731", True), ("20260801", True)]

    def test_needs_init_reflects_pending(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        monkeypatch.setattr(d, "_pending_init_dates", lambda: ["20260730"])
        assert d._needs_init() is True
        monkeypatch.setattr(d, "_pending_init_dates", lambda: [])
        assert d._needs_init() is False

    def test_run_init_nothing_pending(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        calls = []
        monkeypatch.setattr(d, "_pending_init_dates", lambda: [])
        monkeypatch.setattr(d, "_run_merge", lambda *a, **k: calls.append(1))
        d._run_init()
        assert calls == []

    def test_probe_reads_yesterdays_merged(self, tmp_path, monkeypatch):
        """F2: probe source = merged/<yesterday>.jsonl (archive-safe)."""
        d = _daemon(tmp_path)
        (tmp_path / "merged").mkdir(parents=True, exist_ok=True)
        (tmp_path / "merged" / "20260809.jsonl").write_text("{}\n", encoding="utf-8")
        calls = {}
        fake = {"sampled": 10, "known": {"OpenClaw": 5}, "unknown_templates": {}, "system_gap": 0}
        monkeypatch.setattr("oss_loader.scaffold.probe_merged",
                            lambda path, sample_size: calls.update(path=str(path)) or fake)
        d._run_probe()
        assert "20260809.jsonl" in calls["path"]  # yesterday (2026-08-10 minus 1)


class TestMaybeInit:
    """Startup init must survive TOS unavailability (no crash)."""

    def test_tos_failure_skips_init(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        monkeypatch.setattr(d, "_needs_init",
                            lambda: (_ for _ in ()).throw(RuntimeError("TOS down")))
        calls = []
        monkeypatch.setattr(d, "_run_init", lambda: calls.append(1))
        d._maybe_init()  # must not raise
        assert calls == []

    def test_pending_runs_init(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        monkeypatch.setattr(d, "_needs_init", lambda: True)
        calls = []
        monkeypatch.setattr(d, "_run_init", lambda: calls.append(1))
        d._maybe_init()
        assert calls == [1]

    def test_no_pending_skips_init(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path)
        monkeypatch.setattr(d, "_needs_init", lambda: False)
        calls = []
        monkeypatch.setattr(d, "_run_init", lambda: calls.append(1))
        d._maybe_init()
        assert calls == []

    def test_skip_init_flag(self, tmp_path, monkeypatch):
        d = _daemon(tmp_path, skip_init=True)
        calls = []
        monkeypatch.setattr(d, "_run_init", lambda: calls.append(1))
        d._maybe_init()
        assert calls == []


class TestSyncDayBwlimit:
    """F-A regression: sync_day accepts bwlimit_kbps (CLI sync path)."""

    def test_sync_day_accepts_bwlimit(self, tmp_path, monkeypatch):
        from oss_loader.sync import sync_day
        from oss_loader.config import LoaderConfig

        class _FakeClient:
            def list_objects(self, prefix, limit):
                return [], []

        cfg = LoaderConfig(work_dir=tmp_path / "work", merged_dir=tmp_path / "merged",
                           download_dir=tmp_path / "download")
        summary = sync_day(_FakeClient(), cfg, "20260101", bwlimit_kbps=1000)
        assert summary["objects"] == 0


class TestMergeBwlimit:
    """F-B close-out: daemon bulk merges carry the ToD bandwidth budget."""

    def test_merge_passes_bwlimit(self, tmp_path, monkeypatch):
        from oss_loader.sync import sync_day as real_sync_day
        d = _daemon(tmp_path)
        captured = {}
        monkeypatch.setattr("oss_loader.daemon.sync_day",
                            lambda *a, **k: captured.update(k) or {"status": "completed", "sessions": 1})
        d._run_merge("20260809", archive=True)
        assert captured["bwlimit_kbps"] == 102400  # default ceiling

    def test_merge_bwlimit_honors_config(self, tmp_path, monkeypatch):
        from oss_loader.config import LoaderConfig
        config = LoaderConfig(work_dir=tmp_path / "work", merged_dir=tmp_path / "merged",
                              download_bwlimit_day_kbps=3125, download_bwlimit_night_kbps=12800)
        d = PipelineDaemon(config)
        captured = {}
        monkeypatch.setattr("oss_loader.daemon.sync_day",
                            lambda *a, **k: captured.update(k) or {"status": "completed", "sessions": 1})
        d._run_merge("20260809", archive=True)
        assert captured["bwlimit_kbps"] in (3125, 12800)  # ToD pick
