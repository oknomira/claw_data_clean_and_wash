"""oss-pipeline-daemon: resident scheduler for download/merge/sync.

Time model: all scheduling uses Asia/Shanghai (Beijing) wall time — the
machine may run UTC. TOS date dirs are Beijing-day based.

Tasks, each guarded by a TaskLock (work/task_lock/<task>.lock): a tick
that finds its task already running SKIPS the run — no duplicate
downloads, no concurrent merges or rsyncs. Locks live on the shared work
dir (PV in container deployments) so all processes/containers see them.

- download: every --download-interval-min (default 30) fetch TODAY's
  (Beijing) increment; checkpointed, repeated polls are cheap no-ops
- init: on startup, backfill every TOS date lacking a merged output
  (fresh deployment or an interrupted backfill) — per-day
  download+merge+archive, idempotent, resumes from the pending backlog
  before entering the normal rhythm; --skip-init disables
- scaffold probe: runs right AFTER the full merge succeeds (the merge
  backfills yesterday's tail objects, making the raw data complete) —
  scans raw snapshots for known scaffolds and unknown template
  candidates, writes a report to work/reports/ for the scaffold-probe
  skill (name table updates stay human/LLM-confirmed; new scaffolds
  apply from the NEXT day's merge)
- merge full: daily at --merge-full-time (default 01:30) on YESTERDAY's
  data with --archive (the only run that archives originals)
- merge half (optional, --merge-half): daily at --merge-half-time
  (default 13:30) on TODAY's data without archive — preview; the full run
  rewrites the file (marker-driven object-count change)
- sync: rsync merged/ (+ archive/ when OSS_RSYNC_INCLUDE_ARCHIVE=1) to
  OSS_RSYNC_TARGET after a successful merge; --bwlimit chosen by Beijing
  hour (OSS_RSYNC_BWLIMIT_DAY / OSS_RSYNC_BWLIMIT_NIGHT, KB/s)
"""
from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from oss_loader.client import TosClient
from oss_loader.config import LoaderConfig
from oss_loader.lock import TaskLock
from oss_loader.sync import DATA_ROOT, sync_day

logger = logging.getLogger("oss_pipeline_daemon")

BJ = ZoneInfo("Asia/Shanghai")

# Task lock max durations (seconds): a task holding its lock longer than
# this is presumed crashed and taken over.
DOWNLOAD_LOCK_MAX = 10 * 3600   # 27GB @ 1MB/s ≈ 7.5h, headroom for backfill
MERGE_LOCK_MAX = 3 * 3600
SYNC_LOCK_MAX = 14 * 3600


def _now_bj() -> datetime:
    return datetime.now(BJ)


def _next_hhmm(now: datetime, hhmm: str) -> datetime:
    """Next occurrence of hh:mm (today if still ahead, else tomorrow)."""
    hour, minute = (int(x) for x in hhmm.split(":"))
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


class PipelineDaemon:
    def __init__(
        self,
        config: LoaderConfig,
        *,
        download_interval_min: int = 30,
        merge_full_time: str = "01:30",
        merge_half: bool = False,
        merge_half_time: str = "13:30",
        skip_init: bool = False,
        rsync_target: str = "",
        rsync_bwlimit_day: int = 3125,    # KB/s ≈ 25 Mbps (5% of 500Mbps)
        rsync_bwlimit_night: int = 12800,  # KB/s ≈ 100 Mbps (20%)
        rsync_include_archive: bool = False,
        tick_seconds: int = 30,
    ) -> None:
        self.config = config
        self.download_interval_min = download_interval_min
        self.merge_full_time = merge_full_time
        self.merge_half = merge_half
        self.merge_half_time = merge_half_time
        self.skip_init = skip_init
        self.rsync_target = rsync_target
        self.rsync_bwlimit_day = rsync_bwlimit_day
        self.rsync_bwlimit_night = rsync_bwlimit_night
        self.rsync_include_archive = rsync_include_archive
        self.tick_seconds = tick_seconds
        self.lock_dir = config.work_dir / "task_lock"
        self.heartbeat_path = config.work_dir / "daemon.heartbeat"
        self._last_download: datetime | None = None
        self._last_merge_full: datetime | None = None
        self._last_merge_half: datetime | None = None
        self._last_probe: datetime | None = None
        self._last_sync_ok: bool = False
        self._shutdown = False
        self._heartbeat_interval = 15  # seconds; see _heartbeat_loop

    # ── task runners ─────────────────────────────────────────────────

    def _run_download(self) -> None:
        lock = TaskLock(self.lock_dir / "download.lock", DOWNLOAD_LOCK_MAX, "download")
        if not lock.try_acquire():
            logger.info("download tick skipped: another download is running")
            return
        try:
            date_str = _now_bj().strftime("%Y%m%d")
            prefix = f"{DATA_ROOT}/{date_str}/"
            client = TosClient(self.config)
            objects, _ = client.list_objects(prefix, limit=10_000_000)
            if not objects:
                logger.info("download: no objects for %s yet", date_str)
                return
            raw_dir = self.config.download_dir / date_str
            raw_dir.mkdir(parents=True, exist_ok=True)
            # Time-of-day bandwidth budget (same scheme as rsync): night
            # gets the higher cap, day the lower one; 0 disables.
            hour = _now_bj().hour
            bwlimit = (
                self.config.download_bwlimit_night_kbps
                if hour < 8 or hour >= 20
                else self.config.download_bwlimit_day_kbps
            )
            stats = client.download(
                objects,
                raw_dir,
                workers=16,
                checkpoint_dir=self.config.work_dir / "download_checkpoints",
                bwlimit_kbps=bwlimit,
            )
            logger.info(
                "download %s: %d objects, %d downloaded, %d skipped, %d failed (bwlimit=%s KB/s, Beijing %02d:00)",
                date_str, len(objects), stats.succeeded, stats.skipped, len(stats.failed),
                bwlimit, hour,
            )
        except Exception:  # noqa: BLE001 - a failed tick must not kill the daemon
            logger.exception("download tick failed")
        finally:
            lock.release()

    def _run_merge(self, date_str: str, *, archive: bool) -> None:
        lock = TaskLock(self.lock_dir / "merge.lock", MERGE_LOCK_MAX, "merge")
        if not lock.try_acquire():
            logger.info("merge %s skipped: another merge is running", date_str)
            return
        try:
            client = TosClient(self.config)
            # Bulk downloads (full merge, init backfill) respect the same
            # time-of-day bandwidth budget as the download tick (F-B
            # review): night higher, day lower, 0 = unlimited.
            hour = _now_bj().hour
            bwlimit = (
                self.config.download_bwlimit_night_kbps
                if hour < 8 or hour >= 20
                else self.config.download_bwlimit_day_kbps
            )
            summary = sync_day(
                client,
                self.config,
                date_str,
                workers=16,
                sample=True,
                archive=archive,
                bwlimit_kbps=bwlimit,
            )
            logger.info(
                "merge %s: sessions=%s status=%s (bwlimit=%s KB/s, Beijing %02d:00)",
                date_str, summary.get("sessions"), summary.get("status"), bwlimit, hour,
            )
            self._last_sync_ok = summary.get("status") in ("completed", "up_to_date")
        except Exception:  # noqa: BLE001
            logger.exception("merge %s failed", date_str)
            self._last_sync_ok = False
        finally:
            lock.release()

    def _run_sync(self) -> None:
        if not self.rsync_target:
            logger.debug("sync skipped: no OSS_RSYNC_TARGET configured")
            return
        lock = TaskLock(self.lock_dir / "sync.lock", SYNC_LOCK_MAX, "sync")
        if not lock.try_acquire():
            logger.info("sync skipped: another sync is running")
            return
        try:
            if not shutil.which("rsync"):
                logger.error("sync failed: rsync not installed")
                return
            hour = _now_bj().hour
            bwlimit = self.rsync_bwlimit_night if hour < 8 or hour >= 20 else self.rsync_bwlimit_day
            sources = [str(self.config.merged_dir) + "/"]
            if self.rsync_include_archive:
                sources.append(str(self.config.archive_dir) + "/")
            cmd = ["rsync", "-a", "--partial", f"--bwlimit={bwlimit}"] + sources + [self.rsync_target]
            logger.info("sync: %s (bwlimit=%s KB/s, Beijing %02d:00)", " ".join(sources), bwlimit, hour)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=14 * 3600)
            if proc.returncode != 0:
                logger.error("sync failed (rc=%s): %s", proc.returncode, proc.stderr[-2000:])
            else:
                logger.info("sync completed")
        except Exception:  # noqa: BLE001
            logger.exception("sync failed")
        finally:
            lock.release()

    # ── full init (fresh deployment) ─────────────────────────────────

    def _needs_init(self) -> bool:
        """True when TOS has dates with no merged output yet (fresh
        deployment or an interrupted backfill).

        The old check (merged dir empty) broke both the loop (one day
        backfilled → dir non-empty → stop) and resume (restart with a
        non-empty dir never re-entered init) — review finding F1.
        """
        return bool(self._pending_init_dates())

    def _pending_init_dates(self) -> list[str]:
        """TOS dates lacking a merged/<date>.jsonl (backfill backlog)."""
        client = TosClient(self.config)
        _, prefixes = client.list_objects(DATA_ROOT + "/", delimiter="/", limit=1000)
        dates = sorted(
            p.rstrip("/").rsplit("/", 1)[-1]
            for p in prefixes
            if p.rstrip("/").endswith("/") and p.rstrip("/").rsplit("/", 1)[-1].isdigit()
        )
        return [d for d in dates if not (self.config.merged_dir / f"{d}.jsonl").exists()]

    def _run_init(self) -> None:
        """Backfill every pending TOS date: per-day download+merge+archive.

        Idempotent (per-day processed markers / merged file presence) —
        an interrupted init resumes on the next start from the pending
        backlog. Runs before the normal rhythm and blocks it (the
        download stream is the bottleneck anyway).
        """
        dates = self._pending_init_dates()
        logger.info(
            "init: %d TOS dates to backfill: %s .. %s",
            len(dates), dates[0] if dates else "-", dates[-1] if dates else "-",
        )
        if not dates:
            logger.info("init: nothing to backfill")
            return
        lock = TaskLock(self.lock_dir / "init.lock", 90 * 3600, "init")
        if not lock.try_acquire():
            logger.warning("init skipped: another init is running")
            return
        try:
            for date in dates:
                logger.info("init: backfilling %s", date)
                self._run_merge(date, archive=True)
            logger.info("init: backfill complete (%d dates)", len(dates))
        finally:
            lock.release()

    # ── scaffold probe (daily, before the full merge) ───────────────

    def _run_probe(self) -> None:
        """Scan raw snapshots and write a scaffold report to work/reports/.

        Detects unknown template candidates for the scaffold-probe skill;
        name-table updates stay human/LLM-confirmed (never automatic).
        """
        lock = TaskLock(self.lock_dir / "probe.lock", 2 * 3600, "probe")
        if not lock.try_acquire():
            logger.info("probe skipped: another probe is running")
            return
        try:
            from oss_loader.scaffold import probe_merged

            # Probe the merged file of YESTERDAY (the day just merged):
            # the merge archived the raw snapshots away, so download/<date>
            # would sample an incomplete day (review finding F2); the
            # merged file holds the same system prompts and is complete.
            yesterday = (_now_bj() - timedelta(days=1)).strftime("%Y%m%d")
            merged_path = self.config.merged_dir / f"{yesterday}.jsonl"
            if not merged_path.exists():
                logger.info("probe: no merged file for %s yet", yesterday)
                return
            result = probe_merged(merged_path, sample_size=500)
            report_dir = self.config.work_dir / "reports"
            report_dir.mkdir(parents=True, exist_ok=True)
            report = {
                "date": _now_bj().strftime("%Y%m%d"),
                "probe": result,
                "note": "unknown_templates are candidates; update SCAFFOLDS in oss_loader/scaffold.py via the scaffold-probe skill",
            }
            import json

            report_path = report_dir / f"scaffold_probe_{report['date']}.json"
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info(
                "probe: %d snapshots, known %d scaffolds, %d unknown templates → %s",
                result["sampled"], len(result["known"]), len(result["unknown_templates"]), report_path,
            )
            # Automated discovery when the dedicated scaffold LLM is
            # configured: LLM proposes new scaffolds, code applies them
            # additively. Without it the probe report stays for the
            # scaffold-probe skill (human/LLM review).
            if self.config.scaffold_llm_baseurl and self.config.scaffold_llm_model:
                try:
                    from oss_loader.scaffold_llm import run_pipeline

                    merge_report = run_pipeline(self.config, report_path)
                    logger.info(
                        "probe pipeline: +%d scaffolds added, %d skipped, %d rejected",
                        len(merge_report.get("added", [])),
                        len(merge_report.get("skipped", [])),
                        len(merge_report.get("rejected", [])),
                    )
                except Exception:  # noqa: BLE001 - report stays for manual review
                    logger.exception("scaffold LLM pipeline failed (probe report kept)")
        except Exception:  # noqa: BLE001
            logger.exception("probe failed")
        finally:
            lock.release()

    # ── heartbeat (dedicated thread) ─────────────────────────────────

    def _heartbeat_loop(self) -> None:
        """Write the heartbeat every ~15s on a dedicated thread.

        The main loop blocks for minutes to hours inside merge/init/rsync;
        writing the heartbeat there made the container HEALTHCHECK and
        `oss-loader status` report stale during every long task (review:
        single-threaded heartbeat conflict). This thread is independent of
        those blocking tasks.
        """
        while not self._shutdown:
            try:
                self.heartbeat_path.write_text(_now_bj().isoformat(), encoding="utf-8")
            except OSError:
                pass
            time.sleep(self._heartbeat_interval)

    # ── main loop ────────────────────────────────────────────────────

    def _maybe_init(self) -> None:
        """Run the full backfill when pending dates exist (init enabled).

        _needs_init() hits TOS (list_objects); a failure at startup must
        not crash the daemon — skip init and let the normal rhythm's
        download tick retry on its own.
        """
        if self.skip_init:
            return
        try:
            if not self._needs_init():
                return
        except Exception:  # noqa: BLE001
            logger.warning("init check failed (TOS unreachable?) — skipping init, normal rhythm retries")
            return
        logger.info("data dirs have pending dates — running full init before the normal rhythm")
        self._run_init()

    def run(self) -> None:
        logger.info(
            "oss-pipeline-daemon started (interval=%smin, full=%s, half=%s%s, probe=%s, rsync=%s)",
            self.download_interval_min, self.merge_full_time, self.merge_half_time,
            " enabled" if self.merge_half else " disabled", self.rsync_target or "off",
        )
        logger.info(
            "status & ops:  oss-loader status [--date]  |  oss-loader health  |  logs: %s  |  heartbeat: %s  |  locks: %s  |  scaffold reports: %s",
            "stdout/journald", self.heartbeat_path, self.lock_dir, self.config.work_dir / "reports",
        )
        threading.Thread(target=self._heartbeat_loop, name="heartbeat", daemon=True).start()
        self._maybe_init()
        while not self._shutdown:
            now = _now_bj()
            try:
                self._tick(now)
            except Exception:  # noqa: BLE001 - daemon must survive any tick failure
                logger.exception("tick failed")
            time.sleep(self.tick_seconds)

    def _tick(self, now: datetime) -> None:
        # download polling (aligned to interval boundaries)
        if self._last_download is None or (now - self._last_download) >= timedelta(
            minutes=self.download_interval_min
        ):
            self._run_download()
            self._last_download = now
        # merge full (yesterday, with archive)
        if self._is_due(now, self.merge_full_time, self._last_merge_full):
            yesterday = (now - timedelta(days=1)).strftime("%Y%m%d")
            self._run_merge(yesterday, archive=True)
            self._last_merge_full = now
            if self._last_sync_ok:
                # probe AFTER the full merge: the merge's sync backfills
                # yesterday's tail (23:30-24:00 objects the today-only
                # downloader never fetches), so only now is the raw data
                # complete. New scaffolds apply to the NEXT day's merge.
                self._run_probe()
                self._last_probe = now
                self._run_sync()
        # merge half (today, no archive)
        if self.merge_half and self._is_due(now, self.merge_half_time, self._last_merge_half):
            today = now.strftime("%Y%m%d")
            self._run_merge(today, archive=False)
            self._last_merge_half = now
            if self._last_sync_ok:
                self._run_sync()

    @staticmethod
    def _is_due(now: datetime, hhmm: str, last_run: datetime | None) -> bool:
        """Due when the wall clock passed hh:mm and we have not run since
        that hh:mm occurred."""
        if last_run is not None and (now - last_run) < timedelta(hours=23):
            return False
        hour, minute = (int(x) for x in hhmm.split(":"))
        return (now.hour, now.minute) >= (hour, minute)

    def shutdown(self) -> None:
        self._shutdown = True


def _env_int(name: str, default: int) -> int:
    import os

    value = os.getenv(name)
    return int(value) if value else default


def _env_str(name: str, default: str = "") -> str:
    import os

    return os.getenv(name) or default


def main(argv: list[str] | None = None) -> int:
    import os

    parser = argparse.ArgumentParser(prog="oss-pipeline-daemon", description=__doc__)
    parser.add_argument("--download-interval-min", type=int, default=_env_int("OSS_DOWNLOAD_INTERVAL_MIN", 30))
    parser.add_argument("--merge-full-time", default=_env_str("OSS_MERGE_FULL_TIME", "01:30"))
    parser.add_argument("--merge-half", action="store_true", default=os.getenv("OSS_MERGE_HALF", "0") in ("1", "true", "yes"))
    parser.add_argument("--merge-half-time", default=_env_str("OSS_MERGE_HALF_TIME", "13:30"))
    parser.add_argument("--skip-init", action="store_true", default=os.getenv("OSS_SKIP_INIT", "0") in ("1", "true", "yes"))
    parser.add_argument("--tick-seconds", type=int, default=_env_int("OSS_TICK_SECONDS", 30))
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    config = LoaderConfig.load()
    daemon = PipelineDaemon(
        config,
        download_interval_min=args.download_interval_min,
        merge_full_time=args.merge_full_time,
        merge_half=args.merge_half,
        merge_half_time=args.merge_half_time,
        skip_init=args.skip_init,
        rsync_target=os.getenv("OSS_RSYNC_TARGET", ""),
        rsync_bwlimit_day=_env_int("OSS_RSYNC_BWLIMIT_DAY", 3125),
        rsync_bwlimit_night=_env_int("OSS_RSYNC_BWLIMIT_NIGHT", 12800),
        rsync_include_archive=os.getenv("OSS_RSYNC_INCLUDE_ARCHIVE", "0") in ("1", "true", "yes"),
        tick_seconds=args.tick_seconds,
    )
    daemon.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
