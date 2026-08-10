"""TOS client wrapper: listing, head, download with checkpoint + state log."""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from tos import TosClientV2

from oss_loader.config import LoaderConfig

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


@dataclass(slots=True)
class ObjectInfo:
    key: str
    size: int
    last_modified: datetime | None = None

    @property
    def name(self) -> str:
        return self.key.rsplit("/", 1)[-1]


@dataclass(slots=True)
class DownloadStats:
    succeeded: int = 0
    skipped: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    bytes_downloaded: int = 0

    def merge(self, other: "DownloadStats") -> None:
        self.succeeded += other.succeeded
        self.skipped += other.skipped
        self.failed.extend(other.failed)
        self.bytes_downloaded += other.bytes_downloaded


def _human_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{n}B"


class TosClient:
    """Thin wrapper over TosClientV2 with the operations the CLI needs."""

    def __init__(self, config: LoaderConfig, socket_timeout: float = 300.0):
        self.config = config
        # Generous socket timeout: the external cross-region link is lossy and
        # slow (~1MB/s aggregate at 16 workers); short read timeouts surface
        # as flaky failures on large objects.
        self._client = TosClientV2(
            ak=config.ak,
            sk=config.sk,
            endpoint=config.endpoint,
            region=config.region,
            socket_timeout=socket_timeout,
            max_retry_count=3,
        )

    # ── listing ──────────────────────────────────────────────────────

    def list_objects(
        self,
        prefix: str = "",
        delimiter: str | None = None,
        limit: int = 1000,
    ) -> tuple[list[ObjectInfo], list[str]]:
        """List objects under prefix. Returns (objects, common_prefixes)."""
        objects: list[ObjectInfo] = []
        prefixes: list[str] = []
        continuation: str | None = None
        while len(objects) < limit:
            params: dict = {
                "bucket": self.config.bucket,
                "prefix": prefix,
                "max_keys": min(1000, limit - len(objects) + 1),
            }
            if delimiter:
                params["delimiter"] = delimiter
            if continuation:
                params["continuation_token"] = continuation
            resp = self._client.list_objects_type2(**params)
            for o in resp.contents:
                objects.append(
                    ObjectInfo(key=o.key, size=o.size, last_modified=o.last_modified)
                )
            prefixes.extend(p.prefix for p in resp.common_prefixes)
            if not resp.is_truncated:
                break
            continuation = resp.next_continuation_token
        return objects[:limit], prefixes

    def head_object(self, key: str) -> ObjectInfo:
        resp = self._client.head_object(self.config.bucket, key)
        return ObjectInfo(key=key, size=resp.content_length, last_modified=None)

    # ── download ─────────────────────────────────────────────────────

    def download(
        self,
        objects: Iterable[ObjectInfo],
        dest_dir: Path,
        *,
        workers: int = 16,
        checkpoint_dir: Path | None = None,
        force: bool = False,
        progress: Callable[[str, int, int], None] | None = None,
        max_retries: int = 3,
        bwlimit_kbps: int = 0,
    ) -> DownloadStats:
        """Download objects into dest_dir (flat: filename = last key segment).

        Checkpoint: each object's completion is recorded under checkpoint_dir
        as a marker file; interrupted runs skip already-downloaded objects.
        The downloaded byte count is verified against the remote object size
        before a completion marker is written (truncated transfers must not
        be treated as complete). Failed objects are retried with backoff.

        bwlimit_kbps: total download cap in KB/s across ALL worker threads
        (a shared token bucket; 0 = unlimited). Deployment environments
        often require a bandwidth budget — see LoaderConfig
        download_bwlimit_day/night_kbps and the daemon's time-of-day pick.
        """
        stats = DownloadStats()
        dest_dir = Path(dest_dir)
        checkpoint_dir = Path(checkpoint_dir or dest_dir / ".checkpoints")
        dest_dir.mkdir(parents=True, exist_ok=True)
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        # one bucket per run: total cap, not per-stream
        from oss_loader.ratelimit import TokenBucket

        bucket = TokenBucket(bwlimit_kbps * 1024 if bwlimit_kbps > 0 else 0)

        def _one(obj: ObjectInfo) -> tuple[str, str | None]:
            key = obj.key
            target = dest_dir / key.rsplit("/", 1)[-1]
            marker = checkpoint_dir / f"{key.replace('/', '__')}.ok"
            if marker.exists() and target.exists() and not force:
                return key, "skip"
            for attempt in range(max_retries + 1):
                try:
                    # Stream body to disk ourselves: SDK download_file's
                    # checkpoint machinery has heavy per-call overhead for
                    # small objects (objects are 60KB-600KB; re-downloading
                    # a failed object is cheaper than byte-level resume).
                    resp = self._client.get_object(self.config.bucket, key)
                    with open(target, "wb") as f:
                        for chunk in iter(lambda: resp.read(1 << 16), b""):
                            bucket.consume(len(chunk))
                            f.write(chunk)
                    close = getattr(resp, "close", None)
                    if close:
                        close()
                    if target.stat().st_size != obj.size:
                        return key, f"size mismatch ({target.stat().st_size} != {obj.size})"
                    marker.write_text("ok\n")
                    return key, None
                except Exception as exc:  # noqa: BLE001 - retry any transport error
                    if target.exists():
                        target.unlink()
                    if attempt >= max_retries:
                        return key, f"{type(exc).__name__}: {exc}"
                    time.sleep(2 ** attempt)
            return key, "unreachable"

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {pool.submit(_one, obj): obj.key for obj in objects}
            for idx, future in enumerate(as_completed(futures), start=1):
                key, error = future.result()
                if error == "skip":
                    stats.skipped += 1
                elif error is None:
                    stats.succeeded += 1
                    stats.bytes_downloaded += (dest_dir / key.rsplit("/", 1)[-1]).stat().st_size
                else:
                    stats.failed.append((key, error))
                if progress:
                    progress(key, idx, len(futures))
        return stats


def format_object_line(info: ObjectInfo) -> str:
    """Human-readable one-line description for ls output."""
    ts = info.last_modified.strftime("%Y-%m-%d %H:%M:%S") if info.last_modified else "-"
    return f"{_human_size(info.size):>10}  {ts}  {info.key}"
