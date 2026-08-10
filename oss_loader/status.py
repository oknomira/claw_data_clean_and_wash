"""Local processing status per date: downloaded / merged / sampled / archived."""
from __future__ import annotations

import json
import tarfile
import time
from pathlib import Path

from oss_loader.config import LoaderConfig


def _line_count(path: Path) -> int:
    count = 0
    with open(path, encoding="utf-8") as f:
        for _ in f:
            count += 1
    return count


def status_report(config: LoaderConfig, date_str: str | None = None) -> list[dict]:
    """Return per-date status rows (sorted, newest first)."""
    dates: set[str] = set()
    if config.download_dir.is_dir():
        dates.update(p.name for p in config.download_dir.iterdir() if p.is_dir())
    if config.merged_dir.is_dir():
        dates.update(p.stem for p in config.merged_dir.glob("*.jsonl"))
    if config.samples_dir.is_dir():
        dates.update(p.name for p in config.samples_dir.iterdir() if p.is_dir())
    if config.archive_dir.is_dir():
        dates.update(p.stem for p in config.archive_dir.glob("*.tar"))

    rows: list[dict] = []
    for date in sorted(dates, reverse=True):
        if date_str and date != date_str:
            continue
        download_dir = config.download_dir / date
        raw_files = sum(1 for p in download_dir.glob("*.json")) if download_dir.is_dir() else 0
        raw_bytes = (
            sum(p.stat().st_size for p in download_dir.glob("*.json"))
            if download_dir.is_dir()
            else 0
        )
        merged_path = config.merged_dir / f"{date}.jsonl"
        merged_lines = _line_count(merged_path) if merged_path.exists() else 0
        merged_bytes = merged_path.stat().st_size if merged_path.exists() else 0
        samples_dir = config.samples_dir / date
        sample_files = (
            sum(1 for p in samples_dir.glob("*.json") if p.name != "manifest.json")
            if samples_dir.is_dir()
            else 0
        )
        tar_path = config.archive_dir / f"{date}.tar"
        tar_bytes = tar_path.stat().st_size if tar_path.exists() else 0
        rows.append(
            {
                "date": date,
                "raw_files": raw_files,
                "raw_mb": raw_bytes / 1024 / 1024,
                "merged_sessions": merged_lines,
                "merged_mb": merged_bytes / 1024 / 1024,
                "samples": sample_files,
                "archive_mb": tar_bytes / 1024 / 1024,
            }
        )
    return rows


# ── daemon / pipeline overview ───────────────────────────────────────

# TaskLock TTLs (seconds) — mirrors daemon.py's max_duration per task, so
# a crashed task's leftover lock is reported as stale instead of an
# endlessly-growing "running task".
TASK_TTL_SECONDS = {
    "download": 10 * 3600,
    "merge": 3 * 3600,
    "sync": 14 * 3600,
    "probe": 2 * 3600,
    "init": 90 * 3600,
}


def daemon_status(config) -> dict:
    """One-glance pipeline overview: daemon heartbeat, running tasks,
    scaffold discovery state, latest merged date."""
    heartbeat_path = config.work_dir / "daemon.heartbeat"
    heartbeat = {"path": str(heartbeat_path), "alive": False, "age_seconds": None, "timestamp": None}
    try:
        mtime = heartbeat_path.stat().st_mtime
        heartbeat["age_seconds"] = int(time.time() - mtime)
        heartbeat["alive"] = heartbeat["age_seconds"] < 120
        heartbeat["timestamp"] = heartbeat_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass

    tasks = []
    lock_dir = config.work_dir / "task_lock"
    if lock_dir.is_dir():
        for lock_path in sorted(lock_dir.glob("*.lock")):
            entry = {"task": lock_path.stem, "path": str(lock_path)}
            try:
                data = json.loads(lock_path.read_text(encoding="utf-8"))
                entry["pid"] = data.get("pid")
                entry["start"] = time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(float(data.get("start", 0)))
                )
                age = time.time() - float(data.get("start", 0))
                entry["age_minutes"] = int(age / 60)
                # a lock older than its task's TTL is a crash leftover,
                # not a running task (stale takeover applies)
                ttl = TASK_TTL_SECONDS.get(entry["task"])
                entry["stale"] = bool(ttl) and age > ttl
            except (OSError, ValueError, json.JSONDecodeError):
                entry["age_minutes"] = None
                entry["stale"] = False
            tasks.append(entry)

    scaffold = {"probe_report": None, "extra_scaffolds": None}
    reports_dir = config.work_dir / "reports"
    if reports_dir.is_dir():
        reports = sorted(reports_dir.glob("scaffold_probe_*.json"), reverse=True)
        if reports:
            try:
                data = json.loads(reports[0].read_text(encoding="utf-8"))
                scaffold["probe_report"] = {
                    "file": reports[0].name,
                    "known": len(data.get("probe", {}).get("known", {})),
                    "unknown_templates": len(data.get("probe", {}).get("unknown_templates", {})),
                }
            except (OSError, ValueError, json.JSONDecodeError):
                scaffold["probe_report"] = {"file": reports[0].name}
    extra_path = config.work_dir / "scaffolds_extra.json"
    if extra_path.exists():
        try:
            scaffold["extra_scaffolds"] = len(
                json.loads(extra_path.read_text(encoding="utf-8")).get("scaffolds", [])
            )
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    latest_merged = None
    if config.merged_dir.is_dir():
        dates = sorted(
            (p.stem for p in config.merged_dir.glob("*.jsonl")
             if p.stem.isdigit() and not p.stem.endswith(".debug")),
            reverse=True,
        )
        if dates:
            latest_merged = dates[0]

    return {
        "heartbeat": heartbeat,
        "tasks": tasks,
        "scaffold": scaffold,
        "latest_merged": latest_merged,
    }
