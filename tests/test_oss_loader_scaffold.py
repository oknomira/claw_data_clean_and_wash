"""Unit tests for oss_loader.scaffold (scaffold detection + probe)."""

import json

import pytest

from oss_loader.scaffold import detect_scaffold, probe_scaffolds

OPENCLAW_SYS = (
    "You are a personal assistant running inside OpenClaw.  ## Tooling Tool"
    + " description ..." * 50
)
BUSINESS_SYS = "三级医疗机构中药处方质控医师，严格按指定格式输出，仅返回判定结果，无多余解释"


class TestDetectScaffold:
    def test_openclaw_head_phrase(self):
        assert detect_scaffold(OPENCLAW_SYS) == "OpenClaw"

    def test_pi_anchored_phrase(self):
        assert detect_scaffold("You are an expert coding assistant operating inside pi, a coding agent.") == "pi"
        # bare "pi" anywhere must NOT match
        assert detect_scaffold("Use pi 3.14159 in your answer.") == ""

    def test_business_template_not_a_scaffold(self):
        assert detect_scaffold(BUSINESS_SYS) == ""

    def test_empty(self):
        assert detect_scaffold("") == ""
        assert detect_scaffold(None) == ""

    def test_brand_name(self):
        assert detect_scaffold("You are opencode, an interactive CLI tool that helps users.") == "opencode"
        assert detect_scaffold("Claude Code 使用说明：...") == "Claude Code"

    def test_scope_limited_to_head(self):
        # scaffold name beyond HEAD_CHARS must not match
        far = "plain template\n" + ("x" * 1000) + "\nClaude Code"
        assert detect_scaffold(far) == ""


class TestProbeScaffolds:
    def _snapshot(self, system: str | None, rp_system: str | None = None) -> dict:
        messages = []
        if system is not None:
            messages.append({"role": "system", "content": system})
        payload = {
            "model": "u2",
            "request_param": {"messages": messages},
        }
        if rp_system is not None:
            payload["request_param"]["system"] = rp_system
        return payload

    def test_known_unknown_distribution(self, tmp_path):
        raw = tmp_path / "20260804"
        raw.mkdir()
        for i in range(10):
            (raw / f"a{i}.json").write_text(
                json.dumps(self._snapshot(OPENCLAW_SYS if i % 2 == 0 else BUSINESS_SYS)),
                encoding="utf-8",
            )
        result = probe_scaffolds(raw, sample_size=10)
        assert result["sampled"] == 10
        assert result["known"]["OpenClaw"] == 5
        assert "(no system prompt)" not in result["unknown_templates"]

    def test_system_gap_detected(self, tmp_path):
        raw = tmp_path / "20260804"
        raw.mkdir()
        # system only in request_param.system, not in messages
        (raw / "a.json").write_text(
            json.dumps(self._snapshot(None, rp_system=OPENCLAW_SYS)), encoding="utf-8"
        )
        # system in messages (no gap)
        (raw / "b.json").write_text(json.dumps(self._snapshot(BUSINESS_SYS)), encoding="utf-8")
        result = probe_scaffolds(raw, sample_size=10)
        assert result["system_gap"] == 1
