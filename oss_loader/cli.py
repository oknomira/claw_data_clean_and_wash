"""oss-loader CLI: config / ls / cat / download (humans + pipeline shared)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from oss_loader.client import TosClient, format_object_line
from oss_loader.config import LoaderConfig

DEFAULT_URL_PREFIX = "maas-api-llm/chat-api-log/"


@click.group()
@click.pass_context
def cli(ctx):
    """OSS loader - Volcengine TOS file access made simple."""
    ctx.ensure_object(dict)


# ── config ───────────────────────────────────────────────────────────


@cli.command()
@click.option("--endpoint", default=None, help="TOS endpoint (default: tos-cn-shanghai.volces.com)")
@click.option("--region", default=None, help="TOS region (default: cn-shanghai)")
@click.option("--bucket", default=None, help="Bucket name (default: prod-chat-api-log)")
@click.option("--ak", default=None, help="Access Key ID")
@click.option("--sk", default=None, help="Secret Access Key")
@click.option("--scaffold-llm-endpoint", default=None, help="Scaffold-discovery LLM base URL (OpenAI-compatible)")
@click.option("--scaffold-llm-model", default=None, help="Scaffold-discovery LLM model id")
@click.option("--scaffold-llm-key", default=None, help="Scaffold-discovery LLM API key")
@click.option("--show", is_flag=True, help="Show current config (secrets redacted)")
def config(endpoint, region, bucket, ak, sk, scaffold_llm_endpoint, scaffold_llm_model, scaffold_llm_key, show):
    """View or update TOS connection config (stored at ~/.oss_loader/config)."""
    cfg = LoaderConfig.load()
    if show:
        for field, value in cfg.model_dump().items():
            if field in ("ak", "sk", "scaffold_llm_api_key") and value:
                value = value[:6] + "***" + value[-4:]
            click.echo(f"{field} = {value}")
        return
    updates = {
        "endpoint": endpoint,
        "region": region,
        "bucket": bucket,
        "ak": ak,
        "sk": sk,
        "scaffold_llm_baseurl": scaffold_llm_endpoint,
        "scaffold_llm_model": scaffold_llm_model,
        "scaffold_llm_api_key": scaffold_llm_key,
    }
    changed = {k: v for k, v in updates.items() if v is not None}
    if not changed:
        click.echo("Nothing to update. Pass --ak/--sk/--endpoint/--bucket or --scaffold-llm-* to set values.")
        return
    cfg = cfg.model_copy(update=changed)
    cfg.save()
    click.echo(f"Config saved to {Path.home() / '.oss_loader' / 'config'} (0600).")


# ── ls ───────────────────────────────────────────────────────────────


@cli.command()
@click.argument("url", default="", required=False)
@click.option("-d", "--directories", is_flag=True, help="List common prefixes (folders) only")
@click.option("--limit", default=1000, show_default=True, help="Max objects to list")
@click.pass_context
def ls(ctx, url, directories, limit):
    """List TOS objects. URL forms: <bucket>/<prefix> or just <prefix>."""
    cfg = _require_config(ctx)
    prefix = _parse_url(cfg, url)
    client = TosClient(cfg)
    delimiter = "/" if directories else None
    try:
        objects, prefixes = client.list_objects(prefix, delimiter=delimiter, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(f"List failed: {type(exc).__name__}: {exc}") from exc
    for p in prefixes:
        click.echo(f"{'[dir]':>10}  {p}")
    for obj in objects:
        click.echo(format_object_line(obj))
    click.echo(f"\n{len(objects)} object(s), {len(prefixes)} folder(s)")


# ── cat ──────────────────────────────────────────────────────────────


@cli.command()
@click.argument("url")
@click.option("--head", is_flag=True, help="Show object metadata only (no body)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON body")
@click.pass_context
def cat(ctx, url, head, pretty):
    """Print a single object's body (or metadata with --head)."""
    cfg = _require_config(ctx)
    key = _parse_url(cfg, url).rstrip("/")
    client = TosClient(cfg)
    if head:
        try:
            info = client.head_object(key)
        except Exception as exc:  # noqa: BLE001
            raise click.ClickException(f"Head failed: {type(exc).__name__}: {exc}") from exc
        click.echo(f"key  = {info.key}")
        click.echo(f"size = {info.size}")
        return
    try:
        body = client._client.get_object(cfg.bucket, key).read()
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(f"Get failed: {type(exc).__name__}: {exc}") from exc
    text = body.decode("utf-8", errors="replace")
    if pretty:
        try:
            click.echo(json.dumps(json.loads(text), ensure_ascii=False, indent=2))
            return
        except json.JSONDecodeError:
            pass
    click.echo(text)


# ── download ─────────────────────────────────────────────────────────


@cli.command()
@click.argument("url")
@click.option("--dest", type=click.Path(file_okay=False), default=None, help="Destination dir (default: ./download)")
@click.option("--workers", default=16, show_default=True, help="Concurrent downloads")
@click.option("--force", is_flag=True, help="Re-download even if checkpointed")
@click.option("--max-keys", type=int, default=0, help="Download at most N objects (0 = all)")
@click.option("--bwlimit-kbps", type=int, default=0, show_default=True, help="Total download cap in KB/s across all workers (0 = unlimited)")
@click.pass_context
def download(ctx, url, dest, workers, force, max_keys, bwlimit_kbps):
    """Download objects under a URL prefix into a local directory."""
    cfg = _require_config(ctx)
    prefix = _parse_url(cfg, url)
    dest_dir = Path(dest) if dest else cfg.download_dir
    client = TosClient(cfg)
    click.echo(f"Listing {prefix} ...")
    try:
        objects, _ = client.list_objects(prefix, limit=max_keys or 10_000_000)
    except Exception as exc:  # noqa: BLE001
        raise click.ClickException(f"List failed: {type(exc).__name__}: {exc}") from exc
    if max_keys:
        objects = objects[:max_keys]
    if not objects:
        click.echo("No objects found.")
        return
    click.echo(f"Downloading {len(objects)} object(s) into {dest_dir} (workers={workers})...")

    def _progress(key: str, done: int, total: int) -> None:
        if done % 10 == 0 or done == total:
            click.echo(f"  [{done}/{total}] {key.rsplit('/', 1)[-1]}")

    stats = client.download(
        objects,
        dest_dir,
        workers=workers,
        checkpoint_dir=cfg.work_dir / "download_checkpoints",
        force=force,
        progress=_progress,
        bwlimit_kbps=bwlimit_kbps,
    )
    click.echo(f"\nDone: {stats.succeeded} downloaded, {stats.skipped} skipped, {len(stats.failed)} failed")
    for key, error in stats.failed[:10]:
        click.echo(f"  FAILED {key}: {error}")
    if stats.failed:
        sys.exit(1)


# ── sync ─────────────────────────────────────────────────────────────


@cli.command()
@click.option("--date", "date_str", default=None, help="YYYYMMDD (default: today, UTC)")
@click.option("--workers", default=16, show_default=True, help="Concurrent downloads")
@click.option("--max-keys", type=int, default=0, help="Process at most N objects (0 = all)")
@click.option("--bwlimit-kbps", type=int, default=0, show_default=True, help="Total download cap in KB/s (0 = unlimited)")
@click.option("--no-sample", is_flag=True, help="Skip per-model review samples")
@click.option("--archive", "do_archive", is_flag=True, help="Tar raw snapshots after sync (default: off - keep originals; enable for automated runs)")
@click.option("--force", is_flag=True, help="Re-run even if the date is up to date")
@click.option("--max-parse-errors", default=5, show_default=True, help="Tolerated unparsable source objects before marking incomplete")
@click.pass_context
def sync(ctx, date_str, workers, max_keys, bwlimit_kbps, no_sample, do_archive, force, max_parse_errors):
    """Download one day, merge sessions, write merged/<date>.jsonl."""
    from oss_loader.sync import sync_day

    cfg = _require_config(ctx)
    date_str = date_str or _default_date()
    client = TosClient(cfg)
    # Single-instance guard: concurrent syncs corrupt the merged output
    # (two processes truncate/write the same file). This happened on
    # 2026-08-06; the lock is non-blocking so a second instance fails fast.
    import fcntl

    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    lock_fd = open(cfg.work_dir / "sync.lock", "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise click.ClickException("another sync is running (work/sync.lock held)")
    click.echo(f"Syncing {date_str} ...")
    summary = sync_day(
        client,
        cfg,
        date_str,
        workers=workers,
        max_keys=max_keys,
        bwlimit_kbps=bwlimit_kbps,
        sample=not no_sample,
        archive=do_archive,
        force=force,
        max_parse_errors=max_parse_errors,
    )
    for key, value in sorted(summary.items()):
        click.echo(f"  {key} = {value}")
    if summary.get("status") == "incomplete":
        click.echo("ERROR: day not fully processed (download/parse failures); "
                   "marker NOT written - re-run to retry", err=True)
        sys.exit(1)


# ── sample ───────────────────────────────────────────────────────────


@cli.command()
@click.option("--date", "date_str", default=None, help="YYYYMMDD (default: today, UTC)")
@click.option("--per-model", default=2, show_default=True, help="Samples per model")
@click.pass_context
def sample(ctx, date_str, per_model):
    """Extract per-model median-length samples for human review."""
    from oss_loader.sample import sample_day

    cfg = _require_config(ctx)
    date_str = date_str or _default_date()
    click.echo(f"Sampling {date_str} ...")
    summary = sample_day(cfg, date_str, per_model=per_model)
    for key, value in sorted(summary.items()):
        click.echo(f"  {key} = {value}")


def _default_date() -> str:
    from oss_loader.sync import _default_date as _d

    return _d()


# ── archive ──────────────────────────────────────────────────────────


@cli.command()
@click.option("--date", "date_str", default=None, help="YYYYMMDD (default: today, UTC)")
@click.option("--keep", is_flag=True, help="Keep originals after archiving")
@click.pass_context
def archive(ctx, date_str, keep):
    """Tar a day's raw snapshots into archive/<date>.tar (uncompressed)."""
    from oss_loader.archive import archive_day

    cfg = _require_config(ctx)
    date_str = date_str or _default_date()
    click.echo(f"Archiving {date_str} ...")
    summary = archive_day(cfg, date_str, remove_after=not keep)
    for key, value in sorted(summary.items()):
        click.echo(f"  {key} = {value}")


# ── health ───────────────────────────────────────────────────────────


@cli.command()
def health():
    """Container HEALTHCHECK probe: exit 0 when the daemon heartbeat is fresh.

    Reads the config like the daemon does (no credentials required) so a
    work_dir on a PV is honored — the Dockerfile healthcheck delegates
    here instead of hardcoding a path.
    """
    from oss_loader.status import daemon_status

    cfg = LoaderConfig.load()
    ov = daemon_status(cfg)
    if ov["heartbeat"]["alive"]:
        click.echo(f"healthy (heartbeat {ov['heartbeat']['age_seconds']}s ago)")
        sys.exit(0)
    click.echo("unhealthy (daemon heartbeat stale or missing)", err=True)
    sys.exit(1)


# ── probe ────────────────────────────────────────────────────────────


@cli.command()
@click.option("--date", "date_str", default=None, help="YYYYMMDD (default: today, UTC)")
@click.option("--sample", "sample_size", default=500, show_default=True, help="Snapshots to sample")
@click.pass_context
def probe(ctx, date_str, sample_size):
    """Scan raw snapshots: known scaffolds + unknown template heads.

    The unknown heads are candidates for new scaffold names; classify them
    (a human or an LLM, see .claude/skills/scaffold-probe), extend
    SCAFFOLDS in oss_loader/scaffold.py, then re-run this to verify.
    """
    from oss_loader.scaffold import probe_scaffolds

    cfg = _require_config(ctx)
    date_str = date_str or _default_date()
    raw_dir = cfg.download_dir / date_str
    if not raw_dir.is_dir():
        raise click.ClickException(f"no download dir: {raw_dir}")
    click.echo(f"Probing {sample_size} snapshots from {raw_dir} ...")
    result = probe_scaffolds(raw_dir, sample_size=sample_size)
    click.echo(f"sampled {result['sampled']} snapshots; system-in-request_param gap: {result['system_gap']}")
    click.echo("known scaffolds:")
    for name, count in result["known"].items():
        click.echo(f"  {name:<16} {count}")
    click.echo("unknown template heads (first line):")
    for head, count in result["unknown_templates"].items():
        click.echo(f"  {count:>4}  {head}")


# ── daemon ───────────────────────────────────────────────────────────


@cli.command()
@click.option("--download-interval-min", type=int, default=30, show_default=True,
              help="Download polling interval (minutes)")
@click.option("--merge-full-time", default="01:30", show_default=True,
              help="Daily full merge time (Beijing HH:MM, yesterday's data + archive)")
@click.option("--merge-half", is_flag=True, help="Enable the half-day merge (today, no archive)")
@click.option("--merge-half-time", default="13:30", show_default=True, help="Half-day merge time (Beijing)")
@click.option("--skip-init", is_flag=True, help="Skip the full init on empty data dirs")
@click.pass_context
def daemon(ctx, download_interval_min, merge_full_time, merge_half, merge_half_time, skip_init):
    """Run the resident pipeline scheduler (download/merge/sync).

    Runs forever; each task is guarded by a TaskLock (work/task_lock/) —
    a tick that finds its task running skips (no duplicate downloads).
    On startup with empty data dirs a full init (per-day backfill) runs
    before the normal rhythm. Env overrides: OSS_DOWNLOAD_INTERVAL_MIN,
    OSS_MERGE_FULL_TIME, OSS_MERGE_HALF, OSS_MERGE_HALF_TIME,
    OSS_SKIP_INIT, OSS_RSYNC_TARGET,
    OSS_RSYNC_BWLIMIT_DAY/NIGHT (KB/s), OSS_RSYNC_INCLUDE_ARCHIVE.
    """
    from oss_loader.daemon import PipelineDaemon

    import logging

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = _require_config(ctx)
    import os

    daemon = PipelineDaemon(
        cfg,
        download_interval_min=download_interval_min,
        merge_full_time=merge_full_time,
        merge_half=merge_half or os.getenv("OSS_MERGE_HALF", "0") in ("1", "true", "yes"),
        merge_half_time=merge_half_time,
        skip_init=skip_init or os.getenv("OSS_SKIP_INIT", "0") in ("1", "true", "yes"),
        rsync_target=os.getenv("OSS_RSYNC_TARGET", ""),
        rsync_bwlimit_day=int(os.getenv("OSS_RSYNC_BWLIMIT_DAY", "3125")),
        rsync_bwlimit_night=int(os.getenv("OSS_RSYNC_BWLIMIT_NIGHT", "12800")),
        rsync_include_archive=os.getenv("OSS_RSYNC_INCLUDE_ARCHIVE", "0") in ("1", "true", "yes"),
    )
    daemon.run()


# ── status ───────────────────────────────────────────────────────────


@cli.command()
@click.option("--date", "date_str", default=None, help="YYYYMMDD (default: all dates)")
@click.pass_context
def status(ctx, date_str):
    """Show daemon/pipeline overview + per-date status."""
    from oss_loader.status import daemon_status, status_report

    cfg = _require_config(ctx)
    # ── daemon / pipeline overview ──
    ov = daemon_status(cfg)
    hb = ov["heartbeat"]
    if hb["alive"]:
        click.echo(f"daemon: ALIVE (heartbeat {hb['age_seconds']}s ago, {hb['timestamp']})")
    elif hb["age_seconds"] is not None:
        click.echo(f"daemon: STALE (heartbeat {hb['age_seconds']}s ago — not running?)")
    else:
        click.echo("daemon: not running (no heartbeat file)")
    if ov["tasks"]:
        for task in ov["tasks"]:
            age = f"{task['age_minutes']}min" if task["age_minutes"] is not None else "?"
            stale = " [STALE: crash leftover]" if task.get("stale") else ""
            click.echo(f"  task running: {task['task']} (pid {task['pid']}, {age}){stale}")
    else:
        click.echo("  tasks: none running")
    if ov["scaffold"]["probe_report"]:
        pr = ov["scaffold"]["probe_report"]
        click.echo(
            f"scaffold probe: {pr.get('file')} (known {pr.get('known', '?')}, "
            f"unknown {pr.get('unknown_templates', '?')})"
        )
    if ov["scaffold"]["extra_scaffolds"] is not None:
        click.echo(f"scaffold extra table: {ov['scaffold']['extra_scaffolds']} entries")
    if ov["latest_merged"]:
        click.echo(f"latest merged: {ov['latest_merged']}")
    click.echo("")
    # ── per-date status ──
    rows = status_report(cfg, date_str)
    if not rows:
        click.echo("No data found.")
        return
    header = f"{'date':<10} {'raw_files':>10} {'raw_mb':>8} {'sessions':>9} {'merged_mb':>9} {'samples':>8} {'arch_mb':>8}"
    click.echo(header)
    for row in rows:
        click.echo(
            f"{row['date']:<10} {row['raw_files']:>10} {row['raw_mb']:>8.1f} "
            f"{row['merged_sessions']:>9} {row['merged_mb']:>9.1f} "
            f"{row['samples']:>8} {row['archive_mb']:>8.1f}"
        )


# ── helpers ──────────────────────────────────────────────────────────


def _require_config(ctx) -> LoaderConfig:
    cfg = LoaderConfig.load()
    if not cfg.has_credentials():
        raise click.ClickException(
            "No credentials configured. Run: oss-loader config --ak <AK> --sk <SK>"
        )
    return cfg


def _parse_url(cfg: LoaderConfig, url: str) -> str:
    """Accept 'bucket/prefix', absolute 'tos://bucket/prefix', or a path
    relative to the data root prefix (e.g. '20260804' → data_root + '20260804/')."""
    url = url.strip("/")
    if url.startswith("tos://"):
        url = url[len("tos://") :].strip("/")
    if url.startswith(cfg.bucket + "/"):
        return url[len(cfg.bucket) + 1 :] + "/"
    if url.startswith(cfg.bucket):
        return url[len(cfg.bucket) :].lstrip("/") + "/"
    if url:
        return DEFAULT_URL_PREFIX + url + "/"
    return DEFAULT_URL_PREFIX


def main():
    cli(obj={})


if __name__ == "__main__":
    main()
