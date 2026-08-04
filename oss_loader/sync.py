"""sync: download a day's snapshots → rebuild → cluster-merge → daily JSONL."""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from oss_loader.client import TosClient
from oss_loader.config import LoaderConfig
from oss_loader.merge import SessionBuilder, merge_session, parse_snapshot, to_unisound_record

logger = logging.getLogger(__name__)

DATA_ROOT = "maas-api-llm/chat-api-log"


def _default_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def sync_day(
    client: TosClient,
    config: LoaderConfig,
    date_str: str,
    *,
    workers: int = 16,
    max_keys: int = 0,
    keep_raw: bool = True,
) -> dict[str, int]:
    """Download one day's snapshots, merge sessions, write merged JSONL.

    Returns a summary dict (snapshots, sessions, output path, ...).
    """
    prefix = f"{DATA_ROOT}/{date_str}/"
    logger.info("sync_day: prefix=%s workers=%s", prefix, workers)
    objects, _ = client.list_objects(prefix, limit=max_keys or 10_000_000)
    if max_keys:
        objects = objects[:max_keys]
    if not objects:
        logger.info("sync_day: no objects for %s", date_str)
        return {"date": date_str, "objects": 0, "sessions": 0, "output": None}

    raw_dir = config.download_dir / date_str
    stats = client.download(
        (o.key for o in objects),
        raw_dir,
        workers=workers,
        checkpoint_dir=config.work_dir / "download_checkpoints",
    )
    logger.info(
        "sync_day: downloaded=%s skipped=%s failed=%s",
        stats.succeeded,
        stats.skipped,
        len(stats.failed),
    )

    # Parse all snapshots (reuse previously downloaded files too).
    snapshots = []
    for obj in objects:
        local = raw_dir / obj.key.rsplit("/", 1)[-1]
        if not local.exists():
            logger.warning("sync_day: missing local file for %s", obj.key)
            continue
        try:
            payload = json.loads(local.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("sync_day: parse error %s: %s", obj.key, exc)
            continue
        snapshots.append(parse_snapshot(obj.key, payload))

    # Cluster per user directory, then merge.
    by_user: dict[str, list] = defaultdict(list)
    for snap in snapshots:
        by_user[snap.user_id].append(snap)

    records = []
    session_count = 0
    for user_id, chain in sorted(by_user.items()):
        chain.sort(key=lambda s: (s.request_time or "", s.key))
        builder = SessionBuilder()
        for snap in chain:
            builder.add(snap)
        for session in builder.sessions():
            merged = merge_session(list(session))
            record = to_unisound_record(merged)
            if not record["dialog"]:
                # Unisound requires dialog non-empty; skip degenerate sessions.
                logger.warning(
                    "sync_day: skipping empty-dialog session user=%s id=%s",
                    merged.user_id,
                    merged.session_id,
                )
                continue
            records.append(record)
            session_count += 1

    output_path = config.merged_dir / f"{date_str}.jsonl"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    logger.info("sync_day: wrote %s records to %s", len(records), output_path)

    if not keep_raw:
        for obj in objects:
            local = raw_dir / obj.key.rsplit("/", 1)[-1]
            if local.exists():
                local.unlink()

    return {
        "date": date_str,
        "objects": len(objects),
        "downloaded": stats.succeeded,
        "skipped": stats.skipped,
        "failed": len(stats.failed),
        "snapshots_parsed": len(snapshots),
        "sessions": session_count,
        "output": str(output_path),
    }
