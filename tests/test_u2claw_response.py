"""Tests for u2claw response chunk reconstruction."""

import json
import os
from pathlib import Path

import pytest

from claw_data_filter.importers.u2claw_response import (
    extract_finish_reason,
    extract_usage,
    reconstruct_final_assistant_message,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "data" / "u2claw"


def _load_fixture(name: str) -> dict:
    with open(FIXTURE_DIR / name, encoding="utf-8") as f:
        return json.load(f)


# ── Unit tests with hand-crafted chunks ──────────────────────────────


class TestReconstructFinalAssistant:
    """Tests for reconstruct_final_assistant_message()."""

    def test_empty_response_returns_none(self):
        assert reconstruct_final_assistant_message([]) is None
        assert reconstruct_final_assistant_message([{}]) is None

    def test_empty_choices_skipped(self):
        chunks = [
            {"choices": [], "usage": {"total_tokens": 10}},
        ]
        assert reconstruct_final_assistant_message(chunks) is None

    def test_single_content_chunk(self):
        chunks = [
            {
                "choices": [
                    {"delta": {"content": "Hello world"}}
                ]
            }
        ]
        result = reconstruct_final_assistant_message(chunks)
        assert result == {
            "role": "assistant",
            "content": "Hello world",
            "reasoning_content": None,
        }
        assert "tool_calls" not in result

    def test_multiple_content_chunks_concatenated(self):
        chunks = [
            {"choices": [{"delta": {"content": "Hello"}}]},
            {"choices": [{"delta": {"content": " "}}]},
            {"choices": [{"delta": {"content": "World"}}]},
        ]
        result = reconstruct_final_assistant_message(chunks)
        assert result["content"] == "Hello World"

    def test_reasoning_content_concatenated(self):
        chunks = [
            {"choices": [{"delta": {"reasoning_content": "Thinking "}}]},
            {"choices": [{"delta": {"reasoning_content": "step by step"}}]},
            {"choices": [{"delta": {"content": "Answer"}}]},
        ]
        result = reconstruct_final_assistant_message(chunks)
        assert result["reasoning_content"] == "Thinking step by step"
        assert result["content"] == "Answer"

    def test_tool_calls_merged_by_index(self):
        """Tool calls spread across chunks with same index merge correctly."""
        chunks = [
            {
                "choices": [{
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "call_abc",
                             "function": {"name": "search", "arguments": '{"q":'}}
                        ]
                    }
                }]
            },
            {
                "choices": [{
                    "delta": {
                        "tool_calls": [
                            {"index": 0,
                             "function": {"arguments": '"hello"}'}}
                        ]
                    }
                }]
            },
        ]
        result = reconstruct_final_assistant_message(chunks)
        assert result["tool_calls"] == [
            {
                "id": "call_abc",
                "type": "function",
                "function": {"name": "search", "arguments": '{"q":"hello"}'},
            }
        ]

    def test_multiple_tool_calls_across_chunks(self):
        """Two separate tool calls in a single chunk are handled."""
        chunks = [
            {
                "choices": [{
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {"name": "read", "arguments": '{"path":"a.txt"}'},
                            },
                            {
                                "index": 1,
                                "id": "call_2",
                                "function": {"name": "write", "arguments": '{"content":"x"}'},
                            },
                        ]
                    }
                }]
            },
        ]
        result = reconstruct_final_assistant_message(chunks)
        assert len(result["tool_calls"]) == 2
        assert result["tool_calls"][0]["function"]["name"] == "read"
        assert result["tool_calls"][1]["function"]["name"] == "write"

    def test_first_chunk_role_only_skipped(self):
        """The very first chunk often has only role: assistant."""
        chunks = [
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"content": "Actual response"}}]},
        ]
        result = reconstruct_final_assistant_message(chunks)
        assert result["content"] == "Actual response"

    def test_content_and_tool_calls_mixed(self):
        chunks = [
            {"choices": [{"delta": {"content": "Let me search"}}]},
            {
                "choices": [{
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "call_x",
                             "function": {"name": "search", "arguments": "{}"}}
                        ]
                    }
                }]
            },
        ]
        result = reconstruct_final_assistant_message(chunks)
        assert result["content"] == "Let me search"
        assert len(result["tool_calls"]) == 1

    def test_reasoning_with_empty_strings_filtered(self):
        """Empty reasoning strings should not cause junk in output."""
        chunks = [
            {"choices": [{"delta": {"reasoning_content": ""}}]},
            {"choices": [{"delta": {"reasoning_content": "actual"}}]},
            {"choices": [{"delta": {"content": "ok"}}]},
        ]
        result = reconstruct_final_assistant_message(chunks)
        assert result["reasoning_content"] == "actual"

    def test_null_content_not_collected(self):
        chunks = [
            {"choices": [{"delta": {"content": None}}]},
            {"choices": [{"delta": {"content": "text"}}]},
        ]
        result = reconstruct_final_assistant_message(chunks)
        assert result["content"] == "text"


class TestExtractFinishReason:
    def test_from_last_chunk(self):
        chunks = [
            {"choices": [{"delta": {"content": "a"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]
        assert extract_finish_reason(chunks) == "stop"

    def test_empty_response(self):
        assert extract_finish_reason([]) is None
        assert extract_finish_reason(None) is None

    def test_no_finish_reason(self):
        chunks = [{"choices": [{"delta": {"content": "a"}}]}]
        assert extract_finish_reason(chunks) is None

    def test_finds_in_earlier_chunk_when_last_lacks_it(self):
        chunks = [
            {"choices": [{"delta": {"content": "a"}, "finish_reason": "tool_calls"}]},
            {"choices": []},
        ]
        assert extract_finish_reason(chunks) == "tool_calls"


class TestExtractUsage:
    def test_from_last_chunk(self):
        chunks = [
            {"choices": [{"delta": {}}], "usage": {"total_tokens": 42}}
        ]
        assert extract_usage(chunks) == {"total_tokens": 42}

    def test_no_usage(self):
        chunks = [{"choices": [{"delta": {"content": "a"}}]}]
        assert extract_usage(chunks) is None


# ── Integration tests with real fixtures ──────────────────────────────


class TestRealFixtures:
    """Smoke tests against the extracted u2claw test fixtures."""

    @pytest.mark.parametrize("fixture_file", [
        f for f in os.listdir(FIXTURE_DIR)
        if f.endswith(".json") and f != "manifest.json"
    ])
    def test_fixture_produces_valid_result(self, fixture_file):
        rec = _load_fixture(fixture_file)
        resp = rec.get("response", [])

        # Every fixture should either return a valid assistant message or None
        result = reconstruct_final_assistant_message(resp)

        if result is not None:
            assert result.get("role") == "assistant"
            # At least one of content / reasoning / tool_calls must be set
            assert any(
                (result.get("content"), result.get("reasoning_content"),
                 result.get("tool_calls"))
            )
            # tool_calls must have required fields
            for tc in (result.get("tool_calls") or []):
                assert tc.get("id")
                assert tc.get("function", {}).get("name")
                assert isinstance(tc.get("function", {}).get("arguments"), str)

    def test_empty_response_fixture(self):
        rec = _load_fixture("sample_12_id4985.json")
        assert rec.get("response") is None or rec.get("response") == []
        result = reconstruct_final_assistant_message(rec.get("response", []))
        assert result is None

    def test_structure_b_fixture(self):
        """Structure B records must be processable."""
        rec = _load_fixture("sample_05_id7430.json")
        msgs = rec.get("messages")
        assert isinstance(msgs, dict), "Structure B fixture must have dict messages"
        resp = rec.get("response", [])
        result = reconstruct_final_assistant_message(resp)
        assert result is not None
        assert result["role"] == "assistant"
