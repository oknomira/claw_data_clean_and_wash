"""Unit tests for oss_loader.sample (per-model review sampling)."""

import json
from pathlib import Path

import pytest

from oss_loader.config import LoaderConfig
from oss_loader.sample import sample_day


def _write_merged(config: LoaderConfig, records: list[dict]) -> Path:
    path = config.merged_dir / "20260804.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path


def _record(model: str, turns: int, sid: str) -> dict:
    return {
        "id": sid,
        "Chosen": model,
        "dialog": [{"turn_id": i, "Assistant": {"answer": "x"}} for i in range(1, turns + 1)],
    }


def _config(tmp_path: Path) -> LoaderConfig:
    return LoaderConfig(
        merged_dir=tmp_path / "merged",
        samples_dir=tmp_path / "samples",
        work_dir=tmp_path / "work",
    )


class TestSampleDay:
    def test_median_selection(self, tmp_path: Path):
        cfg = _config(tmp_path)
        # turns: 1, 2, 10, 20, 100 → median 10 → picks 10 and 20 (closest)
        records = [
            _record("m", 1, "a"),
            _record("m", 2, "b"),
            _record("m", 10, "c"),
            _record("m", 20, "d"),
            _record("m", 100, "e"),
        ]
        _write_merged(cfg, records)
        summary = sample_day(cfg, "20260804", per_model=2)
        assert summary["samples"] == 2
        manifest = json.loads((cfg.samples_dir / "20260804" / "manifest.json").read_text())
        files = [s["file"] for s in manifest["samples"]]
        assert "m-1.json" in files and "m-2.json" in files
        # median pick: 10; p75 pick: 20 (longer interaction sample)
        turns = sorted(s["turns"] for s in manifest["samples"])
        assert turns == [10, 20]

    def test_fewer_than_per_model_takes_all(self, tmp_path: Path):
        cfg = _config(tmp_path)
        _write_merged(cfg, [_record("m", 3, "a")])
        summary = sample_day(cfg, "20260804", per_model=2)
        assert summary["samples"] == 1
        manifest = json.loads((cfg.samples_dir / "20260804" / "manifest.json").read_text())
        assert manifest["samples"][0]["turns"] == 3

    def test_multiple_models(self, tmp_path: Path):
        cfg = _config(tmp_path)
        records = [_record("u2", 5, "a"), _record("u2", 6, "b"), _record("glm", 7, "c")]
        _write_merged(cfg, records)
        summary = sample_day(cfg, "20260804", per_model=2)
        assert summary["models"] == 2
        assert summary["samples"] == 3  # u2 has 2, glm has 1

    def test_sample_files_match_merged_records(self, tmp_path: Path):
        cfg = _config(tmp_path)
        records = [_record("m", 5, "id-abc")]
        _write_merged(cfg, records)
        sample_day(cfg, "20260804", per_model=2)
        content = json.loads((cfg.samples_dir / "20260804" / "m-1.json").read_text())
        assert content["id"] == "id-abc"
        assert content["Chosen"] == "m"
        assert len(content["dialog"]) == 5

    def test_missing_merged_raises(self, tmp_path: Path):
        cfg = _config(tmp_path)
        with pytest.raises(FileNotFoundError):
            sample_day(cfg, "20260804")


class TestP75Selection:
    """F8 regression: the p75 sample must come from the turn-count-sorted
    list. With turns 1..10 (median 6), indexing the median-distance-sorted
    list picked the turn-2 sample; the true p75 of turn counts is 8."""

    def test_p75_read_from_turn_sorted_list(self, tmp_path: Path):
        cfg = _config(tmp_path)
        records = [_record("m", n, f"id{n}") for n in range(1, 11)]
        _write_merged(cfg, records)
        sample_day(cfg, "20260804", per_model=2)
        manifest = json.loads((cfg.samples_dir / "20260804" / "manifest.json").read_text())
        turns = sorted(s["turns"] for s in manifest["samples"])
        assert turns == [6, 8]
