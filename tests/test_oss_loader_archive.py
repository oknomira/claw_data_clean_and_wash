"""Unit tests for oss_loader.archive (per-day tar archiving)."""

import tarfile
from pathlib import Path

import pytest

from oss_loader.archive import archive_day
from oss_loader.config import LoaderConfig


def _config(tmp_path: Path) -> LoaderConfig:
    return LoaderConfig(
        download_dir=tmp_path / "download",
        archive_dir=tmp_path / "archive",
    )


def _write_snapshot(dir_path: Path, name: str, content: str = "{}") -> Path:
    dir_path.mkdir(parents=True, exist_ok=True)
    path = dir_path / name
    path.write_text(content, encoding="utf-8")
    return path


class TestArchiveDay:
    def test_archives_and_removes(self, tmp_path: Path):
        cfg = _config(tmp_path)
        src = cfg.download_dir / "20260804"
        _write_snapshot(src, "a.json", '{"x": 1}')
        _write_snapshot(src, "b.json", '{"x": 2}')
        summary = archive_day(cfg, "20260804")
        assert summary["archived"] == 2
        assert summary["removed"] == 2
        tar_path = cfg.archive_dir / "20260804.tar"
        assert tar_path.exists()
        with tarfile.open(tar_path) as tar:
            names = sorted(tar.getnames())
        assert names == ["20260804/a.json", "20260804/b.json"]
        assert not list(src.iterdir())

    def test_idempotent(self, tmp_path: Path):
        cfg = _config(tmp_path)
        src = cfg.download_dir / "20260804"
        _write_snapshot(src, "a.json")
        archive_day(cfg, "20260804")
        # second run: tar exists → skip
        summary = archive_day(cfg, "20260804")
        assert summary["archived"] == 0
        assert summary["removed"] == 0

    def test_keep_originals(self, tmp_path: Path):
        cfg = _config(tmp_path)
        src = cfg.download_dir / "20260804"
        _write_snapshot(src, "a.json")
        summary = archive_day(cfg, "20260804", remove_after=False)
        assert summary["removed"] == 0
        assert (src / "a.json").exists()

    def test_missing_dir_raises(self, tmp_path: Path):
        cfg = _config(tmp_path)
        with pytest.raises(FileNotFoundError):
            archive_day(cfg, "20260804")

    def test_empty_dir_noop(self, tmp_path: Path):
        cfg = _config(tmp_path)
        (cfg.download_dir / "20260804").mkdir(parents=True)
        summary = archive_day(cfg, "20260804")
        assert summary["archived"] == 0
        assert not (cfg.archive_dir / "20260804.tar").exists()
