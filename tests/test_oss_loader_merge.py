"""Unit tests for oss_loader.merge (session clustering/merge/serialization)."""

import json

import pytest

from oss_loader.merge import (
    SessionBuilder,
    merge_session,
    parse_snapshot,
    to_unisound_record,
)

SYS = {"role": "system", "content": "You are a helpful assistant."}
USER = {"role": "user", "content": "Hello"}
ASSIST = {"role": "assistant", "content": "Hi there!"}


def _chunk_snapshot(
    key: str,
    user_id: str,
    trace_id: str,
    messages: list[dict],
    *,
    model: str = "u2",
    code: int = 0,
    output: dict | None = None,
) -> dict:
    """Build a synthetic log payload.

    output = {"content": ..., "reasoning_content": ..., "tool_calls": [...]}
    rendered as a non-streamed chat.completion dict (glm shape).
    """
    respose = {
        "id": "chatcmpl-x",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": (output or {}).get("content", ""),
                    "reasoning_content": (output or {}).get("reasoning_content", ""),
                    "tool_calls": (output or {}).get("tool_calls", []),
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    return {
        "id": 1,
        "trace_id": trace_id,
        "code": code,
        "user_id": user_id,
        "model": model,
        "request_time": "2026-08-04 10:00:00",
        "request_param": {"model": model, "messages": messages, "tools": []},
        "respose_content": respose,
    }


# ── parse_snapshot ───────────────────────────────────────────────────


class TestParseSnapshot:
    def test_streaming_chunks_shape(self):
        """u2 shape: list of OpenAI streaming chunks."""
        payload = _chunk_snapshot("k", "u1", "t1", [SYS])
        payload["respose_content"] = [
            {"choices": [{"delta": {"role": "assistant", "reasoning_content": "think "}}]},
            {"choices": [{"delta": {"content": "ans"}}]},
            {"choices": [{"delta": {"content": "wer"}}]},
            {"choices": [{"delta": {}}], "usage": None},
        ]
        snap = parse_snapshot("k", payload)
        assert snap.rebuilt is not None
        assert snap.rebuilt.thought == "think "
        assert snap.rebuilt.answer == "answer"

    def test_full_completion_shape(self):
        """glm shape: non-streamed chat.completion dict."""
        payload = _chunk_snapshot("k", "u1", "t1", [SYS], output={"content": "ans", "reasoning_content": "th"})
        snap = parse_snapshot("k", payload)
        assert snap.rebuilt.answer == "ans"
        assert snap.rebuilt.thought == "th"

    def test_anthropic_sse_shape(self):
        """Anthropic SSE event stream (glm Claude Code logs)."""
        payload = _chunk_snapshot("k", "u1", "t1", [SYS])
        payload["respose_content"] = [
            {"type": "message_start", "message": {"role": "assistant"}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "think "}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hard"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text"}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "answ"}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "er"}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
        snap = parse_snapshot("k", payload)
        assert snap.rebuilt is not None
        assert snap.rebuilt.answer == "answer"
        assert snap.rebuilt.thought == "think hard"
        assert snap.rebuilt.finish_reason == "end_turn"

    def test_anthropic_sse_tool_use(self):
        """SSE tool_use block aggregates input_json_delta into arguments."""
        payload = _chunk_snapshot("k", "u1", "t1", [SYS])
        payload["respose_content"] = [
            {"type": "message_start", "message": {"role": "assistant"}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"path": "'}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '/a/b.md"}'}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
            {"type": "message_stop"},
        ]
        snap = parse_snapshot("k", payload)
        assert snap.rebuilt is not None
        assert snap.rebuilt.answer == ""
        assert snap.rebuilt.finish_reason == "tool_use"
        assert len(snap.rebuilt.tool_calls) == 1
        tc = snap.rebuilt.tool_calls[0]
        assert tc["function"]["name"] == "Read"
        assert tc["function"]["arguments"] == {"path": "/a/b.md"}

    def test_message_content_blocks_reasoning_and_tool_use(self):
        """Anthropic-style message content blocks: thinking→reasoning,
        tool_use→tool_calls."""
        from oss_loader.merge import _extract_reasoning, _extract_tool_calls_from_content

        message = {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "let me think"},
                {"type": "text", "text": "answer text"},
                {"type": "tool_use", "id": "tu1", "name": "Read", "input": {"path": "/x"}},
            ],
        }
        assert _extract_reasoning(message) == "let me think"
        tcs = _extract_tool_calls_from_content(message["content"])
        assert tcs[0]["function"]["name"] == "Read"
        assert tcs[0]["function"]["arguments"] == {"path": "/x"}

    def test_anthropic_nonstreamed_message_shape(self):
        """Anthropic non-streamed full message dict (type=message)."""
        payload = _chunk_snapshot("k", "u1", "t1", [SYS])
        payload["respose_content"] = {
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "think here"},
                {"type": "text", "text": "answer here"},
                {"type": "tool_use", "id": "tu1", "name": "Read", "input": {"path": "/x"}},
            ],
            "stop_reason": "tool_use",
        }
        snap = parse_snapshot("k", payload)
        assert snap.rebuilt is not None
        assert snap.rebuilt.answer == "answer here"
        assert snap.rebuilt.thought == "think here"
        assert snap.rebuilt.finish_reason == "tool_use"
        assert snap.rebuilt.tool_calls[0]["function"]["name"] == "Read"

    def test_failed_snapshot_kept(self):
        payload = _chunk_snapshot("k", "u1", "t1", [SYS], code=400)
        snap = parse_snapshot("k", payload)
        assert snap.code == 400
        assert not snap.ok


# ── clustering ───────────────────────────────────────────────────────


class TestSessionBuilder:
    def test_prefix_chain_single_session(self):
        builder = SessionBuilder()
        # Chain: msg1 ⊂ msg2 (prefix)
        builder.add(parse_snapshot("a", _chunk_snapshot("a", "u", "t1", [SYS, USER])))
        builder.add(
            parse_snapshot(
                "b",
                _chunk_snapshot("b", "u", "t2", [SYS, USER, ASSIST], output={"content": "Hi there!"}),
            )
        )
        sessions = list(builder.sessions())
        assert len(sessions) == 1
        assert len(sessions[0]) == 2

    def test_disjoint_chains_separate(self):
        builder = SessionBuilder()
        # Two independent single-turn requests for the same user.
        m1 = [SYS, {"role": "user", "content": "question A"}]
        m2 = [SYS, {"role": "user", "content": "question B"}]
        builder.add(parse_snapshot("a", _chunk_snapshot("a", "u", "t1", m1)))
        builder.add(parse_snapshot("b", _chunk_snapshot("b", "u", "t2", m2)))
        assert len(list(builder.sessions())) == 2

    def test_heartbeat_timestamp_rewrites_stay_in_chain(self):
        """OpenClaw heartbeat messages are rewritten in place with new
        timestamps; the chain must survive the prefix diff."""
        hb1 = {"role": "user", "content": "[Tue 2026-08-04 07:20 GMT+8] [OpenClaw heartbeat poll]"}
        hb2 = {"role": "user", "content": "[Tue 2026-08-04 07:50 GMT+8] [OpenClaw heartbeat poll]"}
        builder = SessionBuilder()
        builder.add(parse_snapshot("a", _chunk_snapshot("a", "u", "t1", [SYS, hb1])))
        builder.add(
            parse_snapshot(
                "b",
                _chunk_snapshot("b", "u", "t2", [SYS, hb2, ASSIST], output={"content": "Hi there!"}),
            )
        )
        sessions = list(builder.sessions())
        assert len(sessions) == 1

    def test_different_users_never_cluster(self):
        builder = SessionBuilder()
        m = [SYS, USER]
        builder.add(parse_snapshot("a", _chunk_snapshot("a", "u1", "t1", m)))
        builder.add(parse_snapshot("b", _chunk_snapshot("b", "u2", "t2", m)))
        assert len(list(builder.sessions())) == 2


# ── merge ────────────────────────────────────────────────────────────


class TestMergeSession:
    def test_thought_and_model_aligned(self):
        snap_a = parse_snapshot(
            "a",
            _chunk_snapshot("a", "u", "t1", [SYS, USER], model="u2", output={"content": "Hi!", "reasoning_content": "r1"}),
        )
        snap_b = parse_snapshot(
            "b",
            _chunk_snapshot(
                "b",
                "u",
                "t2",
                [SYS, USER, {"role": "assistant", "content": "Hi!"}],
                model="glm-5.2",
                output={"content": "Anything else?", "reasoning_content": "r2"},
            ),
        )
        merged = merge_session([snap_a, snap_b])
        assert len(merged.messages) == 4  # 3 + appended final output
        assert len(merged.thought_by_index) == 2
        # a's output is at index 2, b's appended at index 3
        assert merged.thought_by_index[2] == "r1"
        assert merged.model_by_index[2] == "u2"
        assert merged.thought_by_index[3] == "r2"
        assert merged.model_by_index[3] == "glm-5.2"
        assert merged.final_model == "glm-5.2"

    def test_pure_tool_turn_aligned_by_tool_call_ids(self):
        """A pure tool-call turn (no text) is located by tool_call ids."""
        tool_calls = [
            {"id": "call-x", "type": "function", "function": {"name": "read", "arguments": "{}"}}
        ]
        snap_a = parse_snapshot(
            "a",
            _chunk_snapshot(
                "a",
                "u",
                "t1",
                [SYS, USER],
                output={"content": "", "reasoning_content": "tool reasoning", "tool_calls": tool_calls},
            ),
        )
        # next snapshot contains the assistant turn with the same tool call
        snap_b = parse_snapshot(
            "b",
            _chunk_snapshot(
                "b",
                "u",
                "t2",
                [SYS, USER, {"role": "assistant", "content": "", "tool_calls": tool_calls}],
                output={"content": "done"},
            ),
        )
        merged = merge_session([snap_a, snap_b])
        # a's pure tool turn aligned by ids at index 2
        assert merged.thought_by_index.get(2) is not None
        assert merged.model_by_index.get(2) == "u2"

    def test_failed_snapshot_excluded_from_merge(self):
        snap_ok = parse_snapshot(
            "a",
            _chunk_snapshot("a", "u", "t1", [SYS, USER], output={"content": "Hi!"}),
        )
        snap_bad = parse_snapshot(
            "b",
            _chunk_snapshot("b", "u", "t2", [SYS, USER, {"role": "assistant", "content": "Hi!"}], code=500),
        )
        merged = merge_session([snap_ok, snap_bad])
        assert merged.failed_snapshots == 1
        assert merged.trace_ids == ["t1"]

    def test_tool_call_arguments_parsed_to_object(self):
        tool_calls = [
            {
                "id": "call1",
                "type": "function",
                "function": {"name": "read", "arguments": '{"path": "/a/b.md"}'},
            }
        ]
        snap = parse_snapshot(
            "a",
            _chunk_snapshot(
                "a",
                "u",
                "t1",
                [SYS, USER],
                output={"content": "", "tool_calls": tool_calls},
            ),
        )
        merged = merge_session([snap])
        record = to_unisound_record(merged)
        last_turn = record["dialog"][-1]
        answer_key = next(iter(record["Chosen"].values()))
        tc = last_turn[answer_key]["tool_calls"][0]
        assert tc["function"]["name"] == "read"
        assert tc["function"]["arguments"] == {"path": "/a/b.md"}


# ── serialization ────────────────────────────────────────────────────


class TestToUnisoundRecord:
    def test_required_fields(self):
        snap = parse_snapshot(
            "a",
            _chunk_snapshot("a", "u", "t1", [SYS, USER], model="u2", output={"content": "Hi!"}),
        )
        record = to_unisound_record(merge_session([snap]))
        assert record["id"] == "t1"
        assert record["domain"] == "单轮"
        assert record["task_describe"] == "u2-api_log-en"  # English query
        assert record["data_source"] == "maas_service"
        assert record["Chosen"] == {"default": "u2@default"}
        assert record["Rejected"] == "u2@default"
        answer_key = next(iter(record["Chosen"].values()))
        assert record["dialog"][-1][answer_key]["model"] == "u2"
        assert record["dialog"][-1][answer_key]["reasoning_effort"] == ""

    def test_english_query_suffix(self):
        zh = {"role": "user", "content": "你好，今天天气怎么样？"}
        snap = parse_snapshot(
            "a",
            _chunk_snapshot("a", "u", "t1", [SYS, zh], output={"content": "今天晴"}),
        )
        record = to_unisound_record(merge_session([snap]))
        assert record["task_describe"] == "u2-api_log"

    def test_tools_direct_format(self):
        """glm-style direct tools {name, description, input_schema}."""
        tools = [
            {"name": "Agent", "description": "d", "input_schema": {"type": "object", "properties": {}}}
        ]
        payload = _chunk_snapshot("a", "u", "t1", [SYS, USER], output={"content": "Hi!"})
        payload["request_param"]["tools"] = tools
        snap = parse_snapshot("a", payload)
        record = to_unisound_record(merge_session([snap]))
        assert record["tools"] == [{"name": "Agent", "parameters": {"type": "object", "properties": {}}}]

    def test_tools_converted(self):
        tools = [
            {"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}
        ]
        payload = _chunk_snapshot("a", "u", "t1", [SYS, USER], output={"content": "Hi!"})
        payload["request_param"]["tools"] = tools
        snap = parse_snapshot("a", payload)
        record = to_unisound_record(merge_session([snap]))
        assert record["tools"] == [{"name": "read", "parameters": {"type": "object"}}]


# ── protocol consistency (F1, review round-3) ────────────────────────


class TestProtocolConsistency:
    """Same agent trajectory expressed in OpenAI vs Anthropic protocol
    must produce identical dialog structure (F1 fix)."""

    TOOL_CALL_TRAJECTORY = [
        ("openai", [
            SYS,
            USER,
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "call_1", "type": "function",
                             "function": {"name": "Read", "arguments": '{"path": "/a/b.md"}'}}]},
            {"role": "tool", "content": "file content"},
            {"role": "assistant", "content": "I read it"},
        ]),
        ("anthropic", [
            SYS,
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1",
                                               "name": "Read", "input": {"path": "/a/b.md"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                          "content": "file content"}]},
            {"role": "assistant", "content": "I read it"},
        ]),
    ]

    def _record(self, messages: list[dict]) -> dict:
        payload = _chunk_snapshot("k", "u1", "t1", messages, output={"content": ""})
        snap = parse_snapshot("k", payload)
        return to_unisound_record(merge_session([snap]))

    def test_tool_result_lands_in_tool_field(self):
        """Both protocols: tool result → Tool field, user text → User field."""
        rec = self._record(self.TOOL_CALL_TRAJECTORY[1][1])  # anthropic
        assert rec["dialog"][0]["User"] == "Hello"
        assert "Tool" not in rec["dialog"][0]
        assert rec["dialog"][1]["Tool"] == ["file content"]
        assert "User" not in rec["dialog"][1]

    def test_openai_anthropic_identical_dialog(self):
        dialogs = [self._record(m)["dialog"] for _, m in self.TOOL_CALL_TRAJECTORY]
        a, b = dialogs
        assert a == b
        assert a[1]["Tool"] == ["file content"]
        # tool_calls normalized to arguments-as-object in both protocols
        assert a[0]["Assistant"]["tool_calls"][0]["function"]["arguments"] == {"path": "/a/b.md"}
        assert a[1]["u2@default"]["answer"] == "I read it"

    def test_mixed_message_dual_anchor(self):
        """user text + tool_result in one Anthropic message → dual-anchor turn."""
        messages = [
            SYS,
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "result text"},
                {"type": "text", "text": "and my follow-up"},
            ]},
            {"role": "assistant", "content": "got it"},
        ]
        rec = self._record(messages)
        turn = rec["dialog"][0]
        assert turn["User"] == "and my follow-up"
        assert turn["Tool"] == ["result text"]

    def test_pure_tool_result_not_polluting_query(self):
        """task_describe must not be derived from tool output text."""
        messages = [
            SYS,
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1",
                                               "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                          "content": "English tool output text here"}]},
            {"role": "assistant", "content": "好的"},
        ]
        rec = self._record(messages)
        assert rec["task_describe"] == "u2-api_log"  # not ...-en (query is Chinese)


class TestScaffoldDomain:
    """F12: scaffold detection gates the Agent domain label."""

    def test_agent_domain_with_scaffold(self):
        messages = [
            {"role": "system", "content": "You are a personal assistant running inside OpenClaw. " * 3},
            USER,
        ]
        snap = parse_snapshot("k", _chunk_snapshot("k", "u1", "t1", messages, output={"content": "hi"}))
        rec = to_unisound_record(merge_session([snap]))
        assert rec["domain"] == "GeneralAgent"
        assert rec["scaffold"] == "OpenClaw"
        assert rec["query_source"] == ""

    def test_general_domain_without_scaffold(self):
        snap = parse_snapshot("k", _chunk_snapshot("k", "u1", "t1", [SYS, USER], output={"content": "hi"}))
        rec = to_unisound_record(merge_session([snap]))
        assert rec["domain"] == "单轮"
        assert rec["scaffold"] == ""


class TestReusableToolLeak:
    """N5: a stale tool result must not leak into a later turn."""

    def _record(self, messages: list[dict]) -> dict:
        payload = _chunk_snapshot("k", "u1", "t1", messages, output={"content": ""})
        return to_unisound_record(merge_session([parse_snapshot("k", payload)]))

    def test_consecutive_user_texts_no_leak(self):
        messages = [
            SYS,
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1",
                                               "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                          "content": "result text"}]},
            {"role": "user", "content": "first follow-up"},
            {"role": "user", "content": "second follow-up"},
            {"role": "assistant", "content": "done"},
        ]
        rec = self._record(messages)
        turns = rec["dialog"]
        # turn 0 is the assistant tool_use round (empty User); turn 1 is
        # anchored by the LAST user text — the stale tool result must not
        # leak into it (N5)
        assert turns[-1]["User"] == "second follow-up"
        assert "Tool" not in turns[-1]

    def test_dual_anchor_survives_consecutive_user(self):
        """user[tool_result] → user[text] → assistant keeps the Tool anchor."""
        messages = [
            SYS,
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1",
                                               "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                          "content": "result text"}]},
            {"role": "user", "content": "my follow-up"},
            {"role": "assistant", "content": "done"},
        ]
        rec = self._record(messages)
        turn = rec["dialog"][-1]
        assert turn["User"] == "my follow-up"
        assert turn["Tool"] == ["result text"]


class TestReasoningEffort:
    """reasoning_effort extraction + Chosen@effort (review 2026-08-06)."""

    def _two_snapshot_chain(self):
        """snap1 (effort=high) produces a1; snap2 (effort=max) produces a2."""
        p1 = _chunk_snapshot("s1", "u1", "t1", [SYS, USER], output={"content": "a1"})
        p1["request_param"]["output_config"] = {"effort": "high"}
        p2 = _chunk_snapshot(
            "s2", "u1", "t1",
            [SYS, USER, {"role": "assistant", "content": "a1"},
             {"role": "user", "content": "再问"}],
            output={"content": "a2"},
        )
        p2["request_param"]["output_config"] = {"effort": "max"}
        s1 = parse_snapshot("s1", p1)
        s2 = parse_snapshot("s2", p2)
        return merge_session([s1, s2])

    def test_output_config_effort_extracted(self):
        snap = parse_snapshot("k", _chunk_snapshot("k", "u1", "t1", [SYS, USER],
                                                   output={"content": "a"}))
        assert snap.effort == ""  # no config → empty
        payload = _chunk_snapshot("k", "u1", "t1", [SYS, USER], output={"content": "a"})
        payload["request_param"]["output_config"] = {"effort": "xhigh"}
        assert parse_snapshot("k", payload).effort == "xhigh"

    def test_reasoning_effort_fallback(self):
        payload = _chunk_snapshot("k", "u1", "t1", [SYS, USER], output={"content": "a"})
        payload["request_param"]["reasoning_effort"] = "low"
        assert parse_snapshot("k", payload).effort == "low"
        # output_config wins over reasoning_effort
        payload["request_param"]["output_config"] = {"effort": "high"}
        assert parse_snapshot("k", payload).effort == "high"

    def test_per_turn_mapping_across_snapshots(self):
        merged = self._two_snapshot_chain()
        rec = to_unisound_record(merged)
        dialogs = rec["dialog"]
        # turn 0 (a1) came from snap1 → effort=high; turn 1 (a2) from snap2 → max
        assert dialogs[0]["Assistant"]["reasoning_effort"] == "high"
        assert dialogs[1][next(iter(rec["Chosen"].values()))]["reasoning_effort"] == "max"

    def test_chosen_suffix_from_last_turn(self):
        rec = to_unisound_record(self._two_snapshot_chain())
        assert rec["Chosen"] == {"max": "u2@max"}
        assert rec["Rejected"] == "u2@max"

    def test_chosen_default_suffix_without_effort(self):
        snap = parse_snapshot("k", _chunk_snapshot("k", "u1", "t1", [SYS, USER],
                                                   output={"content": "a"}))
        rec = to_unisound_record(merge_session([snap]))
        assert rec["Chosen"] == {"default": "u2@default"}


class TestAnthropicToolTurnAlignment:
    """_align_output must align Anthropic pure tool turns (tool_use in
    content blocks) so effort/thought/model attribute to the producing
    snapshot (review reasoning_effort_fix, 2026-08-07)."""

    def test_pure_tool_turn_effort_from_producer(self):
        # snap1 (effort=high) produces a pure tool_use turn
        p1 = _chunk_snapshot("s1", "u1", "t1", [SYS, USER], output={"content": ""})
        p1["request_param"]["output_config"] = {"effort": "high"}
        p1["respose_content"] = {
            "type": "message",
            "content": [{"type": "tool_use", "id": "toolu_abc", "name": "Read",
                         "input": {"path": "/a"}}],
            "stop_reason": "tool_use",
        }
        # snap2 (effort=max) backfills the tool_use message and answers
        p2 = _chunk_snapshot(
            "s2", "u1", "t1",
            [SYS, USER,
             {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_abc",
                                                "name": "Read", "input": {"path": "/a"}}]}],
            output={"content": "answer"},
        )
        p2["request_param"]["output_config"] = {"effort": "max"}
        merged = merge_session([parse_snapshot("s1", p1), parse_snapshot("s2", p2)])
        rec = to_unisound_record(merged)
        turn0 = rec["dialog"][0]["Assistant"]
        # the tool_use turn was produced by snap1 → effort=high, not max
        assert turn0["reasoning_effort"] == "high"
        assert turn0["model"] == "u2"
        assert turn0["tool_calls"][0]["function"]["name"] == "Read"
        # the final turn keeps snap2's effort
        assert rec["dialog"][-1][next(iter(rec["Chosen"].values()))]["reasoning_effort"] == "max"


class TestLastTurnKeyMatchesChosen:
    """Spec :20/:26/:41-42: the Chosen value must appear as the key of
    the last dialog turn's assistant."""

    def test_last_turn_key_is_chosen(self):
        snap = parse_snapshot("k", _chunk_snapshot("k", "u1", "t1", [SYS, USER],
                                                   output={"content": "a"}))
        rec = to_unisound_record(merge_session([snap]))
        assert rec["Chosen"] == {"default": "u2@default"}
        last = rec["dialog"][-1]
        assert "Assistant" not in last
        assert last["u2@default"]["answer"] == "a"
        # earlier turns keep the Assistant key
        assert len(rec["dialog"]) == 1  # single turn here

    def test_multi_turn_only_last_renamed(self):
        p1 = _chunk_snapshot("s1", "u1", "t1", [SYS, USER], output={"content": "a1"})
        p1["request_param"]["output_config"] = {"effort": "high"}
        p2 = _chunk_snapshot(
            "s2", "u1", "t1",
            [SYS, USER, {"role": "assistant", "content": "a1"},
             {"role": "user", "content": "再问"}],
            output={"content": "a2"},
        )
        p2["request_param"]["output_config"] = {"effort": "max"}
        rec = to_unisound_record(merge_session([parse_snapshot("s1", p1), parse_snapshot("s2", p2)]))
        assert rec["Chosen"] == {"max": "u2@max"}
        assert rec["dialog"][0]["Assistant"]["answer"] == "a1"  # earlier turn: Assistant
        last = rec["dialog"][-1]
        assert "Assistant" not in last
        assert last["u2@max"]["answer"] == "a2"
