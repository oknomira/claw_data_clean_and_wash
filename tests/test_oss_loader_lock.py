"""Unit tests for oss_loader.lock (TaskLock mutual exclusion)."""

import os
import time
from pathlib import Path

from oss_loader.lock import TaskLock


class TestTaskLock:
    def test_acquire_release(self, tmp_path: Path):
        lock = TaskLock(tmp_path / "l.lock", max_duration=3600, task_name="download")
        assert lock.try_acquire()
        assert lock.path.exists()
        assert lock._start is not None
        lock.release()
        assert not lock.path.exists()

    def test_second_holder_rejected(self, tmp_path: Path):
        path = tmp_path / "l.lock"
        a = TaskLock(path, max_duration=3600)
        b = TaskLock(path, max_duration=3600)
        assert a.try_acquire()
        assert not b.try_acquire()  # live holder → skip
        a.release()
        assert b.try_acquire()
        b.release()

    def test_stale_takeover(self, tmp_path: Path):
        path = tmp_path / "l.lock"
        a = TaskLock(path, max_duration=10)
        assert a.try_acquire()
        # age the lock beyond max_duration (simulate a crashed task)
        old = time.time() - 100
        os.utime(path, (old, old))
        b = TaskLock(path, max_duration=10)
        assert b.try_acquire()  # stale → taken over
        b.release()

    def test_release_does_not_delete_new_holder(self, tmp_path: Path):
        path = tmp_path / "l.lock"
        a = TaskLock(path, max_duration=10)
        assert a.try_acquire()
        old = time.time() - 100
        os.utime(path, (old, old))
        b = TaskLock(path, max_duration=10)
        assert b.try_acquire()  # b takes over
        a.release()  # stale holder releases late — must NOT delete b's lock
        assert path.exists()
        assert b.try_acquire() is False  # b still holds it
        b.release()
        assert not path.exists()
