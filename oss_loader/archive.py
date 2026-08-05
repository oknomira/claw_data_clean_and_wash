"""Per-day tar archiving of raw snapshots (uncompressed).

After a day is merged, its raw snapshot files are tarred into
archive/<date>.tar (no compression, per phase plan: 按日不压缩存档) and the
originals are removed so the download dir does not accumulate tens of
thousands of small files.
"""
from __future__ import annotations

import logging
import os
import tarfile
from pathlib import Path

from oss_loader.config import LoaderConfig

logger = logging.getLogger(__name__)


def archive_day(config: LoaderConfig, date_str: str, *, remove_after: bool = True) -> dict[str, int]:
    """Tar download/<date>/ into archive/<date>.tar; optionally remove originals.

    Idempotent: an existing archive/<date>.tar is left untouched. The tar
    is written to a temp file first and renamed on success; originals are
    only removed after the archive is complete and its member count
    matches the source file count.
    """
    src_dir = config.download_dir / date_str
    if not src_dir.is_dir():
        raise FileNotFoundError(f"no download dir: {src_dir}")
    files = sorted(p for p in src_dir.iterdir() if p.is_file() and p.suffix == ".json")
    if not files:
        logger.info("archive_day: nothing to archive for %s", date_str)
        return {"date": date_str, "archived": 0, "removed": 0, "tar": None}

    config.archive_dir.mkdir(parents=True, exist_ok=True)
    tar_path = config.archive_dir / f"{date_str}.tar"
    if tar_path.exists():
        logger.info("archive_day: %s already archived", tar_path)
        return {"date": date_str, "archived": 0, "removed": 0, "tar": str(tar_path)}

    tmp_path = tar_path.with_suffix(".tar.tmp")
    with tarfile.open(tmp_path, "w") as tar:
        for path in files:
            tar.add(path, arcname=f"{date_str}/{path.name}")
    os.replace(tmp_path, tar_path)

    removed = 0
    if remove_after:
        with tarfile.open(tar_path) as tar:
            member_count = len(tar.getmembers())
        if member_count == len(files):
            for path in files:
                path.unlink()
            removed = len(files)
            logger.info("archive_day: archived %s files to %s", removed, tar_path)
        else:
            logger.warning(
                "archive_day: member count mismatch (%s vs %s), keeping originals",
                member_count,
                len(files),
            )
    return {"date": date_str, "archived": len(files), "removed": removed, "tar": str(tar_path)}
