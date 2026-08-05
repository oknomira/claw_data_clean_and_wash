"""Local processing status per date: downloaded / merged / sampled / archived."""
from __future__ import annotations

import json
import tarfile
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
