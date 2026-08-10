"""Unit tests for oss_loader.scaffold_llm (LLM proposes, code applies)."""

import json
from pathlib import Path

import pytest

from oss_loader.config import LoaderConfig
from oss_loader.scaffold import detect_scaffold
from oss_loader.scaffold_llm import _parse_proposals, merge_proposals, review_candidates, run_pipeline


def _config(tmp_path: Path, **kwargs) -> LoaderConfig:
    defaults = dict(
        work_dir=tmp_path / "work",
        scaffold_llm_baseurl="http://llm.test/v1",
        scaffold_llm_model="scaffold-qwen",
        scaffold_llm_api_key="dummy",
    )
    defaults.update(kwargs)
    return LoaderConfig(**defaults)


class TestParseProposals:
    def test_plain_json(self):
        text = '{"proposals": [{"name": "FooAgent", "patterns": ["You are FooAgent"], "reason": "r"}]}'
        assert _parse_proposals(text)[0]["name"] == "FooAgent"

    def test_fenced_json(self):
        text = '```json\n{"proposals": [{"name": "Bar", "patterns": ["x"]}]}\n``` trailing'
        assert _parse_proposals(text)[0]["name"] == "Bar"

    def test_trailing_prose(self):
        text = 'Here you go:\n{"proposals": []}\nHope that helps'
        assert _parse_proposals(text) == []

    def test_invalid_raises(self):
        with pytest.raises(ValueError):
            _parse_proposals("no json at all")


class TestMergeProposals:
    def test_additive_merge(self, tmp_path):
        cfg = _config(tmp_path)
        report = merge_proposals(cfg, [
            {"name": "NewAgent", "patterns": ["You are NewAgent, a coding agent"], "reason": "r"},
        ])
        assert [e["name"] for e in report["added"]] == ["NewAgent"]
        extra = json.loads((tmp_path / "work" / "scaffolds_extra.json").read_text(encoding="utf-8"))
        assert extra["scaffolds"][0]["name"] == "NewAgent"

    def test_duplicate_skipped(self, tmp_path):
        cfg = _config(tmp_path)
        merge_proposals(cfg, [{"name": "NewAgent", "patterns": ["You are NewAgent, a coding agent"]}])
        report = merge_proposals(cfg, [{"name": "NewAgent", "patterns": ["another pattern"]}])
        assert report["added"] == []
        assert report["skipped"][0]["name"] == "NewAgent"
        # first entry untouched (additive, no overwrite)
        extra = json.loads((tmp_path / "work" / "scaffolds_extra.json").read_text(encoding="utf-8"))
        assert extra["scaffolds"][0]["patterns"] == ["You are NewAgent, a coding agent"]

    def test_source_names_skipped(self, tmp_path):
        cfg = _config(tmp_path)
        report = merge_proposals(cfg, [{"name": "OpenClaw", "patterns": ["You are OpenClaw"]}])
        assert report["added"] == []
        assert report["skipped"][0]["reason"] == "already in table"

    def test_invalid_rejected(self, tmp_path):
        cfg = _config(tmp_path)
        report = merge_proposals(cfg, [
            {"name": "bad name!!!", "patterns": ["You are x"]},
            {"name": "Tiny", "patterns": ["short"]},  # pattern < 8 chars
            {"name": "NoPattern", "patterns": []},
        ])
        assert report["added"] == []
        assert len(report["rejected"]) == 3

    def test_extra_table_enables_detection(self, tmp_path):
        cfg = _config(tmp_path)
        merge_proposals(cfg, [{"name": "NewAgent", "patterns": ["You are NewAgent, a coding agent"]}])
        assert detect_scaffold("You are NewAgent, a coding agent for terminals.", cfg.work_dir) == "NewAgent"
        # without work_dir the extra table is not consulted
        assert detect_scaffold("You are NewAgent, a coding agent for terminals.") == ""


class TestReviewCandidates:
    def test_uses_scaffold_llm_config(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        captured = {}

        def fake_post(url, json=None, headers=None, timeout=None):
            captured["url"] = url
            captured["model"] = json["model"]
            captured["headers"] = headers
            return _FakeResponse('{"proposals": []}')

        monkeypatch.setattr("oss_loader.scaffold_llm.httpx.post", fake_post)
        review_candidates(cfg, {"- (5×) You are FooAgent, ...": 5})
        assert captured["url"] == "http://llm.test/v1/chat/completions"
        assert captured["model"] == "scaffold-qwen"
        assert captured["headers"]["Authorization"] == "Bearer dummy"

    def test_missing_config_raises(self, tmp_path):
        cfg = _config(tmp_path, scaffold_llm_baseurl="", scaffold_llm_model="")
        with pytest.raises(ValueError, match="not configured"):
            review_candidates(cfg, {"x": 1})

    def test_proposals_returned(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        payload = {"proposals": [{"name": "FooAgent", "patterns": ["You are FooAgent"], "reason": "r"}]}
        monkeypatch.setattr(
            "oss_loader.scaffold_llm.httpx.post",
            lambda *a, **k: _FakeResponse(json.dumps(payload)),
        )
        assert review_candidates(cfg, {"You are FooAgent, ...": 3}) == payload["proposals"]


class TestRunPipeline:
    def test_end_to_end_from_report(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        report_path = tmp_path / "scaffold_probe_20260810.json"
        report_path.write_text(json.dumps({
            "date": "20260810",
            "probe": {
                "sampled": 500,
                "known": {"OpenClaw": 30},
                "unknown_templates": {"- (3×) You are FooAgent, a terminal agent": 3},
            },
        }), encoding="utf-8")
        monkeypatch.setattr(
            "oss_loader.scaffold_llm.httpx.post",
            lambda *a, **k: _FakeResponse(json.dumps({
                "proposals": [{"name": "FooAgent", "patterns": ["You are FooAgent, a terminal agent"], "reason": "r"}],
            })),
        )
        report = run_pipeline(cfg, report_path)
        assert [e["name"] for e in report["added"]] == ["FooAgent"]
        assert detect_scaffold("You are FooAgent, a terminal agent for X.", cfg.work_dir) == "FooAgent"

    def test_no_unknowns_no_llm_call(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        report_path = tmp_path / "scaffold_probe_20260810.json"
        report_path.write_text(json.dumps({"probe": {"unknown_templates": {}}}), encoding="utf-8")
        called = []
        monkeypatch.setattr("oss_loader.scaffold_llm.review_candidates",
                            lambda *a, **k: called.append(1) or [])
        assert run_pipeline(cfg, report_path)["added"] == []
        assert called == []


class _FakeResponse:
    def __init__(self, content: str):
        self._content = content

    def raise_for_status(self):
        return None

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}
