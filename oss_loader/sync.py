"""sync: download a day's snapshots → rebuild → cluster-merge → daily JSONL.

Streams per user: list objects (sorted by key, so user_id is contiguous),
then for each user download → parse → cluster-merge → write → release
memory. Only the current user's snapshots live in memory at once; output
records are written incrementally (a full day of materialized records
would not fit in memory).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from oss_loader.client import ObjectInfo, TosClient
from oss_loader.config import LoaderConfig
from oss_loader.merge import SessionBuilder, merge_session, parse_snapshot, to_unisound_record

logger = logging.getLogger(__name__)

DATA_ROOT = "maas-api-llm/chat-api-log"


def _default_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def _user_id_of(key: str) -> str:
    # maas-api-llm/chat-api-log/<date>/<user_id>/<trace_id>.json
    parts = key.split("/")
    return parts[3] if len(parts) > 3 else ""


def _reload_messages(raw_dir: Path, key: str) -> list[dict]:
    """Re-read a snapshot's request messages from disk (post-release)."""
    local = raw_dir / key.rsplit("/", 1)[-1]
    try:
        payload = json.loads(local.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("sync_day: reload error %s: %s", key, exc)
        return []
    return (payload.get("request_param") or {}).get("messages") or []


def _group_objects_by_user(objects: list[ObjectInfo]) -> list[tuple[str, list[ObjectInfo]]]:
    """Group objects by user_id, preserving key order within each user."""
    groups: list[tuple[str, list[ObjectInfo]]] = []
    current: list[ObjectInfo] = []
    current_user = None
    for obj in objects:
        user = _user_id_of(obj.key)
        if user != current_user:
            if current:
                groups.append((current_user, current))
            current_user = user
            current = []
        current.append(obj)
    if current:
        groups.append((current_user, current))
    return groups


def sync_day(
    client: TosClient,
    config: LoaderConfig,
    date_str: str,
    *,
    workers: int = 16,
    max_keys: int = 0,
    keep_raw: bool = True,
    sample: bool = True,
    per_model: int = 2,
    archive: bool = False,
    force: bool = False,
    max_parse_errors: int = 5,
) -> dict[str, int]:
    """Download one day's snapshots, merge sessions, write merged JSONL.

    Returns a summary dict (snapshots, sessions, output path, ...).
    """
    prefix = f"{DATA_ROOT}/{date_str}/"
    logger.info("sync_day: prefix=%s workers=%s", prefix, workers)
    timings: dict[str, float] = {}
    total_start = time.perf_counter()
    _t = time.perf_counter()
    objects, _ = client.list_objects(prefix, limit=max_keys or 10_000_000)
    timings["list"] = time.perf_counter() - _t
    if max_keys:
        objects = objects[:max_keys]
    # Defensive sort: _group_objects_by_user assumes key order (user_id
    # contiguous) to keep one user's snapshots together. TOS returns keys
    # sorted (S3 semantics), but an unsorted list would silently shatter
    # sessions across groups (F10, review round-3).
    objects.sort(key=lambda o: o.key)
    if not objects:
        logger.info("sync_day: no objects for %s", date_str)
        return {"date": date_str, "objects": 0, "sessions": 0, "output": None}

    # Incremental skip: if the object count matches the last processed run
    # (historical dates stop growing), skip the full re-parse.
    marker_path = config.work_dir / "processed" / f"{date_str}.marker"
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    if not force:
        try:
            last_count = int(marker_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            last_count = -1
        if last_count == len(objects):
            # Report the real session count instead of 0 on the skip path
            # (F13, review round-3).
            merged_path = config.merged_dir / f"{date_str}.jsonl"
            skipped_sessions = 0
            if merged_path.exists():
                with open(merged_path, encoding="utf-8") as fh:
                    skipped_sessions = sum(1 for _ in fh)
            logger.info("sync_day: %s up to date (%s objects), skipping", date_str, last_count)
            return {
                "date": date_str,
                "objects": len(objects),
                "downloaded": 0,
                "skipped": 0,
                "failed": 0,
                "snapshots_parsed": 0,
                "sessions": skipped_sessions,
                "output": str(merged_path),
                "status": "up_to_date",
            }

    raw_dir = config.download_dir / date_str
    raw_dir.mkdir(parents=True, exist_ok=True)
    groups = _group_objects_by_user(objects)

    session_count = 0
    downloaded_total = 0
    skipped_total = 0
    failed_total = 0
    parse_errors = 0
    parsed_total = 0
    duplicates_total = 0
    failed_chains = 0
    failed_chain_snapshots = 0

    # Debug mode (max_keys) must never overwrite the production merged file
    # or the processed marker: it writes a .debug.jsonl and skips the marker.
    if max_keys:
        output_path = config.merged_dir / f"{date_str}.debug.jsonl"
        debug_mode = True
    else:
        output_path = config.merged_dir / f"{date_str}.jsonl"
        debug_mode = False
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not debug_mode and output_path.exists():
        # Backup the previous production output before overwriting it.
        # rename is atomic and O(1) (unlike copy2, which half-writes a
        # multi-GB file if the process is killed mid-copy).
        backup_path = output_path.with_suffix(".jsonl.bak")
        if backup_path.exists():
            backup_path.unlink()
        output_path.rename(backup_path)
    with open(output_path, "w", encoding="utf-8") as out_f:
        for group_index, (user_id, keys) in enumerate(groups, start=1):
            if group_index % 10 == 0:
                # Periodic flush: an OOM kill must not lose an entire
                # day's merged output to Python's block buffering.
                out_f.flush()
            if group_index % 20 == 0 or group_index == len(groups):
                logger.info(
                    "sync_day: progress user=%s %d/%d sessions=%d",
                    user_id,
                    group_index,
                    len(groups),
                    session_count,
                )
            # ── download this user's objects ──
            _t = time.perf_counter()
            stats = client.download(
                keys,  # this user's objects only (per-user streaming)
                raw_dir,
                workers=workers,
                checkpoint_dir=config.work_dir / "download_checkpoints",
            )
            timings["download"] = timings.get("download", 0.0) + time.perf_counter() - _t
            downloaded_total += stats.succeeded
            skipped_total += stats.skipped
            failed_total += len(stats.failed)

            # ── parse + merge this user's snapshots ──
            # Two passes bound memory: pass 1 reads only request_time for
            # ordering (no snapshot objects kept); pass 2 parses and adds
            # one snapshot at a time, releasing messages right after
            # clustering (peak RSS is then bounded by chain tails, not by
            # all of a big user's snapshots at once - ~47GB before).
            _t = time.perf_counter()
            meta: list[tuple[str, str]] = []
            for obj in keys:  # this user's objects only (per-user streaming)
                key = obj.key
                local = raw_dir / key.rsplit("/", 1)[-1]
                if not local.exists():
                    logger.warning("sync_day: missing local file for %s", key)
                    parse_errors += 1
                    continue
                try:
                    with open(local, encoding="utf-8") as fh:
                        payload = json.load(fh)
                except (json.JSONDecodeError, OSError) as exc:
                    logger.warning("sync_day: parse error %s: %s", key, exc)
                    parse_errors += 1
                    continue
                meta.append((key, str(payload.get("request_time") or "")))
            meta.sort(key=lambda item: item[1])

            builder = SessionBuilder()
            for key, _ in meta:
                local = raw_dir / key.rsplit("/", 1)[-1]
                try:
                    with open(local, encoding="utf-8") as fh:
                        payload = json.load(fh)
                except (json.JSONDecodeError, OSError) as exc:
                    logger.warning("sync_day: parse error %s: %s", key, exc)
                    parse_errors += 1
                    continue
                builder.add(parse_snapshot(key, payload))
            parsed_total += len(meta)
            timings["parse"] = timings.get("parse", 0.0) + time.perf_counter() - _t
            # Reset the stopwatch: merge_write must measure only the
            # merge+write segment, not parse again (F2, review round-3).
            _t = time.perf_counter()
            duplicates_total += builder.duplicates
            for session in builder.sessions():
                chain = list(session)
                # merge_session merges over the ok snapshots (code==0);
                # its 'latest' is the last ok snapshot. Re-read that one's
                # context - full messages were released after clustering.
                ok_chain = [s for s in chain if s.ok]
                if not ok_chain:
                    # All snapshots failed (code!=0): failed calls are
                    # skipped for output rebuild (decision #10), so a chain
                    # with no successful call has no output to export.
                    # Skip it and record the scale (F13, review round-3).
                    failed_chains += 1
                    failed_chain_snapshots += len(chain)
                    logger.warning(
                        "sync_day: skipping all-failed session user=%s id=%s snapshots=%d",
                        chain[0].user_id if chain else "?",
                        chain[0].trace_id if chain else "?",
                        len(chain),
                    )
                    continue
                latest = ok_chain[-1]
                if latest.messages is None:
                    latest.messages = _reload_messages(raw_dir, latest.key)
                merged = merge_session(chain)
                record = to_unisound_record(merged)
                if not record["dialog"]:
                    # Unisound requires dialog non-empty; skip degenerate sessions.
                    logger.warning(
                        "sync_day: skipping empty-dialog session user=%s id=%s",
                        merged.user_id,
                        merged.session_id,
                    )
                    continue
                out_f.write(json.dumps(record, ensure_ascii=False) + "\n")
                session_count += 1
            timings["merge_write"] = timings.get("merge_write", 0.0) + time.perf_counter() - _t
        out_f.flush()

    logger.info("sync_day: wrote %s records to %s", session_count, output_path)

    # Mark processed with the object count for incremental skip next run
    # (skipped in debug mode). NEVER mark a day processed when any download
    # failed (a flaky external link must not silently make the day's
    # sessions permanently disappear). A small number of parse errors is
    # tolerated - the source objects themselves are corrupt (verified on
    # 2026-08-06: 3 sHHT objects re-downloaded byte-identical and still
    # fail JSON parsing), so strict incompleteness would deadlock the day
    # in a permanent --force loop.
    incomplete = failed_total > 0 or parse_errors > max_parse_errors
    if not debug_mode and not incomplete:
        marker_path.write_text(str(len(objects)), encoding="utf-8")
    elif parse_errors > 0:
        logger.warning(
            "sync_day: %s parse errors tolerated (max_parse_errors=%s), day marked complete",
            parse_errors,
            max_parse_errors,
        )

    if sample and not debug_mode:
        from oss_loader.sample import sample_day as _sample_day

        _t = time.perf_counter()
        _sample_day(config, date_str, per_model=per_model)
        timings["sample"] = time.perf_counter() - _t

    if archive and not debug_mode:
        # Tar the day's raw snapshots and remove the originals (F11,
        # review round-3). Default OFF: automated runs should enable it
        # (self-archiving), development runs keep originals so --force
        # re-runs do not need a full re-download.
        from oss_loader.archive import archive_day as _archive_day

        _t = time.perf_counter()
        _archive_day(config, date_str)
        timings["archive"] = time.perf_counter() - _t

    if not keep_raw:
        for obj in objects:
            local = raw_dir / obj.key.rsplit("/", 1)[-1]
            if local.exists():
                local.unlink()

    # Independent wall-clock total: sum() would double-count parse
    # (F2, review round-3).
    timings["total"] = time.perf_counter() - total_start
    return {
        "date": date_str,
        "objects": len(objects),
        "downloaded": downloaded_total,
        "skipped": skipped_total,
        "failed": failed_total,
        "parse_errors": parse_errors,
        "snapshots_parsed": parsed_total,
        "duplicates_dropped": duplicates_total,
        "failed_chains_skipped": failed_chains,
        "failed_chain_snapshots": failed_chain_snapshots,
        "sessions": session_count,
        "output": str(output_path),
        "status": "incomplete" if incomplete else "completed",
        "timing_seconds": {k: round(v, 1) for k, v in sorted(timings.items())},
    }
