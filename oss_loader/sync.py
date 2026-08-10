"""sync: download a day's snapshots → rebuild → cluster-merge → daily JSONL.

User groups are independent (cluster key = user_id), so they are processed
in parallel: a process pool handles download → parse → cluster → merge →
serialize per group into a per-group part file (work/parts/<date>/), and
the main process copies the parts into merged in submit order — memory
bounded everywhere (a big user's records never live in RAM as a whole:
N1) and the output byte order is deterministic across --force runs (N2).
Two-pass parse + released messages keep per-worker memory bounded (see
SessionBuilder; F4: parse was 67.2% of wall time single-threaded).
"""
from __future__ import annotations

import json
import logging
import shutil
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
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


def _per_worker_bwlimit(bwlimit_kbps: int, group_count: int, workers: int) -> int:
    """Split a total download budget across the actual pool.

    Denominator is the POOL SIZE (workers), not the group count: groups
    are processed in parallel by the pool, so per-worker = total / pool
    keeps the aggregate cap at the configured value (review F-B: the
    group-count denominator over-throttled by groups/pool ~17x).
    """
    if bwlimit_kbps <= 0:
        return 0
    pool = 1 if group_count == 1 else max(1, workers)
    return bwlimit_kbps // pool


def _process_user_group(args: dict) -> dict:
    """One user group's full pipeline, in a worker process.

    download (1 stream per worker, so total download concurrency = pool
    size) → two-pass parse → cluster → merge → serialize to a per-group
    part file (work/parts/<date>/<group_index>_<user>.jsonl). Only the
    part path + stats are returned: holding a big user's records in memory
    (up to ~1GB) and pickling them back broke the memory-bounded design
    (N1, review round-3); the main process reads parts in submit order for
    deterministic output (N2).
    """
    config = LoaderConfig(**args["config"])
    client = TosClient(config)
    raw_dir = Path(args["raw_dir"])
    objects: list[ObjectInfo] = args["objects"]
    user_id = args["user_id"]
    part_dir = Path(args["part_dir"])
    part_dir.mkdir(parents=True, exist_ok=True)
    part_path = part_dir / f"{args['group_index']:04d}_{user_id.replace('/', '_')}.jsonl"

    timings: dict[str, float] = {}
    _t = time.perf_counter()
    stats = client.download(
        objects,
        raw_dir,
        workers=1,
        checkpoint_dir=config.work_dir / "download_checkpoints",
        bwlimit_kbps=args.get("bwlimit_kbps", 0),
    )
    timings["download"] = time.perf_counter() - _t

    # ── two-pass parse (memory-bounded, see sync_day notes) ──
    meta: list[tuple[str, str]] = []
    parse_errors = 0
    for obj in objects:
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

    _t = time.perf_counter()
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
    timings["parse"] = time.perf_counter() - _t

    _t = time.perf_counter()
    session_count = 0
    failed_chains = 0
    failed_chain_snapshots = 0
    with open(part_path, "w", encoding="utf-8") as part_f:
        for session in builder.sessions():
            chain = list(session)
            # merge_session merges over the ok snapshots (code==0); its
            # 'latest' is the last ok snapshot. Re-read that one's context -
            # full messages were released after clustering.
            ok_chain = [s for s in chain if s.ok]
            if not ok_chain:
                # All snapshots failed (code!=0): failed calls are skipped
                # for output rebuild (decision #10), so a chain with no
                # successful call has no output to export. Skip it and
                # record the scale (F13, review round-3).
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
            record = to_unisound_record(merged, work_dir=config.work_dir)
            if not record["dialog"]:
                # Unisound requires dialog non-empty; skip degenerate sessions.
                logger.warning(
                    "sync_day: skipping empty-dialog session user=%s id=%s",
                    merged.user_id,
                    merged.session_id,
                )
                continue
            part_f.write(json.dumps(record, ensure_ascii=False) + "\n")
            session_count += 1
    timings["merge_write"] = time.perf_counter() - _t

    return {
        "user_id": user_id,
        "part": str(part_path),
        "downloaded": stats.succeeded,
        "skipped": stats.skipped,
        "failed_keys": stats.failed,
        "parse_errors": parse_errors,
        "snapshots_parsed": len(meta),
        "duplicates": builder.duplicates,
        "failed_chains": failed_chains,
        "failed_chain_snapshots": failed_chain_snapshots,
        "sessions": session_count,
        "timings": timings,
        "error": None,
    }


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
    bwlimit_kbps: int = 0,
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
    failed_groups = 0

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
    # ── per-user processing: parallel across user groups ──
    # Groups are independent (cluster key = user_id), so the CPU-heavy
    # parse+merge runs in a process pool (F4, review round-3: parse was
    # 67.2% of wall time, single-threaded before). Each worker streams its
    # own downloads at 1 concurrent stream → total download concurrency =
    # pool size. The main process writes merged serially and flushes
    # periodically so an OOM kill cannot lose a whole day to block
    # buffering; per-group records never accumulate (written on receipt).
    def _absorb(result: dict) -> None:
        """Copy one group's part file into merged and aggregate stats.

        Reads the part in chunks (a big user's part can be ~1GB; holding
        it whole would re-break the memory-bounded design, N1).
        """
        nonlocal downloaded_total, skipped_total, failed_total, parse_errors
        nonlocal parsed_total, duplicates_total, failed_chains
        nonlocal failed_chain_snapshots, session_count, failed_groups
        if result.get("error"):
            failed_groups += 1
            logger.error(
                "sync_day: user group %s failed: %s",
                result.get("user_id", "?"),
                result["error"],
            )
            return
        part_path = result["part"]
        try:
            with open(part_path, encoding="utf-8") as pf:
                while True:
                    chunk = pf.read(1 << 20)
                    if not chunk:
                        break
                    out_f.write(chunk)
        except OSError as exc:
            failed_groups += 1
            logger.error("sync_day: reading part %s failed: %s", part_path, exc)
            return
        Path(part_path).unlink(missing_ok=True)
        downloaded_total += result["downloaded"]
        skipped_total += result["skipped"]
        failed_total += len(result["failed_keys"])
        parse_errors += result["parse_errors"]
        parsed_total += result["snapshots_parsed"]
        duplicates_total += result["duplicates"]
        failed_chains += result["failed_chains"]
        failed_chain_snapshots += result["failed_chain_snapshots"]
        session_count += result["sessions"]
        for key, value in result["timings"].items():
            timings[key] = timings.get(key, 0.0) + value

    with open(output_path, "w", encoding="utf-8") as out_f:
        part_dir = config.work_dir / "parts" / date_str
        if part_dir.exists():
            # Stale parts from an interrupted run must not leak into the
            # new output.
            shutil.rmtree(part_dir, ignore_errors=True)
        # Total bandwidth budget split across the actual pool size
        # (approximate total cap; a cross-process shared bucket would need
        # file-level coordination — review F-B).
        per_worker_bwlimit = _per_worker_bwlimit(bwlimit_kbps, len(groups), workers)
        worker_args = [
            {
                "config": config.model_dump(mode="json"),
                "raw_dir": str(raw_dir),
                "user_id": user_id,
                "group_index": index,
                "part_dir": str(part_dir),
                "objects": keys,
                "bwlimit_kbps": per_worker_bwlimit,
            }
            for index, (user_id, keys) in enumerate(groups)
        ]
        results: dict[int, dict] = {}
        if len(worker_args) == 1:
            # Single group: run inline, no pool overhead.
            results[0] = _process_user_group(worker_args[0])
        else:
            with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
                futures = {
                    pool.submit(_process_user_group, a): a["group_index"]
                    for a in worker_args
                }
                for done, future in enumerate(as_completed(futures), start=1):
                    try:
                        result = future.result()
                    except Exception as exc:  # noqa: BLE001 - a failed group must not kill the day
                        logger.error("sync_day: user group crashed: %s", exc)
                        result = {"error": f"{type(exc).__name__}: {exc}"}
                    results[futures[future]] = result
                    if done % 20 == 0 or done == len(futures):
                        logger.info(
                            "sync_day: groups done %d/%d sessions=%d",
                            done,
                            len(futures),
                            session_count,
                        )
        # Deterministic output: write parts in submit order (N2, review
        # round-3) — completion order would make merged byte-order vary
        # between --force runs and break reproducibility.
        for written, group_index in enumerate(sorted(results), start=1):
            _absorb(results[group_index])
            if written % 10 == 0 or written == len(results):
                # Periodic flush: an OOM kill must not lose an entire
                # day's output to block buffering.
                out_f.flush()
        out_f.flush()
        shutil.rmtree(part_dir, ignore_errors=True)

    logger.info("sync_day: wrote %s records to %s", session_count, output_path)

    # Mark processed with the object count for incremental skip next run
    # (skipped in debug mode). NEVER mark a day processed when any download
    # failed (a flaky external link must not silently make the day's
    # sessions permanently disappear). A small number of parse errors is
    # tolerated - the source objects themselves are corrupt (verified on
    # 2026-08-06: 3 sHHT objects re-downloaded byte-identical and still
    # fail JSON parsing), so strict incompleteness would deadlock the day
    # in a permanent --force loop.
    incomplete = failed_total > 0 or parse_errors > max_parse_errors or failed_groups > 0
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
        "failed_groups": failed_groups,
        "sessions": session_count,
        "output": str(output_path),
        "status": "incomplete" if incomplete else "completed",
        "timing_seconds": {k: round(v, 1) for k, v in sorted(timings.items())},
    }
