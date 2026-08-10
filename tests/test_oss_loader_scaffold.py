"""Unit tests for oss_loader.scaffold (scaffold detection + probe)."""

import json

import pytest

from oss_loader.scaffold import detect_scaffold, extract_system_prompt, load_extra_scaffolds, probe_merged, probe_scaffolds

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


class TestExtractSystemPrompt:
    """N6: request_param.system fallback (messages missing system)."""

    def test_messages_priority(self):
        rp = {"messages": [{"role": "system", "content": "from messages"}],
              "system": "from field"}
        assert extract_system_prompt(rp) == "from messages"

    def test_fallback_string(self):
        rp = {"messages": [], "system": "plain string"}
        assert extract_system_prompt(rp) == "plain string"

    def test_fallback_text_blocks(self):
        rp = {"messages": [{"role": "user", "content": "hi"}],
              "system": [{"type": "text", "text": "You are X."},
                         {"type": "text", "text": " Behave."}]}
        assert extract_system_prompt(rp) == "You are X. Behave."

    def test_billing_header_injection_skipped(self):
        rp = {"messages": [],
              "system": [{"type": "text",
                          "text": "x-anthropic-billing-header: cc_version=2.1; cc_entrypoint=cli;"},
                         {"type": "text", "text": "You are Claude Code."}]}
        assert extract_system_prompt(rp) == "You are Claude Code."

    def test_non_text_blocks_ignored(self):
        rp = {"messages": [],
              "system": [{"type": "image", "source": {}},
                         {"type": "text", "text": "real"}]}
        assert extract_system_prompt(rp) == "real"

    def test_nothing(self):
        assert extract_system_prompt({"messages": []}) == ""
        assert extract_system_prompt({}) == ""

    def test_parse_snapshot_uses_fallback(self):
        """End-to-end: parse_snapshot fills system_prompt from the field."""
        from oss_loader.merge import parse_snapshot
        payload = {
            "trace_id": "t1", "user_id": "u1", "model": "u2", "code": 0,
            "request_time": "2026-08-04 10:00:00",
            "request_param": {"messages": [{"role": "user", "content": "hi"}],
                              "system": [{"type": "text", "text": "You are a personal assistant running inside OpenClaw. X"}]},
            "respose_content": {"choices": [{"message": {"content": "ok"}}]},
        }
        snap = parse_snapshot("k", payload)
        assert snap.system_prompt == "You are a personal assistant running inside OpenClaw. X"


class TestProbeMerged:
    """F2: probe from the merged JSONL (archive-safe source)."""

    def test_distribution_from_merged(self, tmp_path):
        merged = tmp_path / "20260804.jsonl"
        lines = [
            {"system_prompt": "You are a personal assistant running inside OpenClaw. X", "id": "a"},
            {"system_prompt": "You are a personal assistant running inside OpenClaw. Y", "id": "b"},
            {"system_prompt": "三级医疗机构中药处方质控医师，严格按指定格式输出", "id": "c"},
            {"system_prompt": "", "id": "d"},
        ]
        merged.write_text("\n".join(json.dumps(l, ensure_ascii=False) for l in lines), encoding="utf-8")
        result = probe_merged(merged, sample_size=10)
        assert result["sampled"] == 4
        assert result["known"]["OpenClaw"] == 2
        assert "(no system prompt)" in result["unknown_templates"]
        # business prompt stays unknown (not a scaffold)
        assert any("三级医疗机构" in h for h in result["unknown_templates"])

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            probe_merged(tmp_path / "nope.jsonl")


class TestExtraTableCache:
    """F3: extra table cached by mtime, refreshed on write."""

    def test_cache_refresh_on_mtime_change(self, tmp_path):
        extra = tmp_path / "work" / "scaffolds_extra.json"
        extra.parent.mkdir(parents=True)
        extra.write_text(json.dumps({"scaffolds": [
            {"name": "A", "patterns": ["You are A, a coding agent"]}]}), encoding="utf-8")
        first = load_extra_scaffolds(tmp_path / "work")
        assert first[0][0] == "A"
        # same mtime → cached (same object)
        assert load_extra_scaffolds(tmp_path / "work") is first
        # rewrite → mtime changes → reloaded
        import time
        time.sleep(0.01)
        extra.write_text(json.dumps({"scaffolds": [
            {"name": "A", "patterns": ["You are A, a coding agent"]},
            {"name": "B", "patterns": ["You are B, another coding agent"]}]}), encoding="utf-8")
        second = load_extra_scaffolds(tmp_path / "work")
        assert [n for n, _ in second] == ["A", "B"]
