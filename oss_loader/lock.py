"""Task-level mutual exclusion across processes and containers.

The scheduler (download polling, daily merge, rsync) must never run two
instances of the same task: a polling tick firing while a download is
still running must skip, not double-download. `flock` semantics are
unreliable on shared volumes (NFS/PV), so this uses an atomic
O_CREAT|O_EXCL lock file with a stale-takeover fallback: a lock older
than max_duration is treated as dead (crashed task) and taken over.

The lock file lives under work/task_lock/ (shared PV in container
deployments) so all replicas/containers see the same lock.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)


class TaskLock:
    """Non-blocking file lock with stale takeover.

    try_acquire() returns True exactly once per holder; release() removes
    the lock only if this process still holds it (pid+start match), so a
    stale holder's late release can never delete a newer holder's lock.
    """

    def __init__(self, path: Path, max_duration: float, task_name: str = "") -> None:
        self.path = Path(path)
        self.max_duration = max_duration
        self.task_name = task_name
        self._start: float | None = None
        self._token: str | None = None

    def try_acquire(self) -> bool:
        """Atomically create the lock file.

        Returns False when another task holds it (skip this run) or when
        a stale lock could not be taken over (race).
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if not self._is_stale():
                    return False
                # Stale lock (crashed task): take it over. Unlink then
                # retry the atomic create (never truncate in place — a
                # live holder could be between create and write).
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            self._start = time.time()
            self._token = uuid.uuid4().hex
            payload = {
                "pid": os.getpid(),
                "start": self._start,
                "token": self._token,
                "task": self.task_name,
            }
            try:
                os.write(fd, json.dumps(payload).encode())
            finally:
                os.close(fd)
            return True
        return False

    def release(self) -> None:
        if self._start is None or self._token is None:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            # Only delete when WE still hold it: a stale holder's late
            # release must not delete a newer holder's lock (start-time
            # comparison alone races within the same second/process).
            if data.get("token") == self._token:
                self.path.unlink()
        except (OSError, ValueError):
            pass
        self._start = None
        self._token = None

    def _is_stale(self) -> bool:
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return False
        return age > self.max_duration
