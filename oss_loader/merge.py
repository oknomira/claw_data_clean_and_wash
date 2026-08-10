"""Session merge for chat-api-log snapshots → Unisound-format records.

Verified data facts (2026-08-04):
- One snapshot = one API call log: request_param.messages (full cumulative
  context) + respose_content (OpenAI streaming chunks of THIS request's
  final output only; reasoning arrives as delta.reasoning_content).
- The output of snapshot k (rebuilt from its respose_content) appears in
  snapshot k+1's messages, appended right after len(messages[k]) — so text
  matching can align each rebuilt (answer, thought) to its assistant turn.
- A user_id directory may hold several independent session chains; cluster
  by message-prefix matching, not by directory.

Merge strategy:
- Session = latest snapshot's messages (full conversation) + the latest
  rebuilt output (the final assistant turn, which is not yet in messages).
- thought per assistant turn comes from rebuilding each snapshot and
  aligning its answer text into the final messages.
- model per turn = the snapshot's top-level model.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from claw_data_filter.importers.u2claw_response import (
    extract_finish_reason,
    reconstruct_final_assistant_message,
)
from oss_loader.scaffold import detect_scaffold, extract_system_prompt

logger = logging.getLogger(__name__)

# Unisound output identity (per grill decisions, 2026-08-04)
TASK_DESCRIBE = "api_log"
DATA_SOURCE = "maas_service"


@dataclass(slots=True)
class RebuiltTurn:
    """This snapshot's own output (the final assistant turn of its request)."""

    answer: str = ""
    thought: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str | None = None


@dataclass(slots=True)
class Snapshot:
    """One chat-api-log snapshot (one API call log)."""

    key: str
    user_id: str
    trace_id: str
    model: str
    request_time: str | None
    code: int = 0
    messages: list[dict[str, Any]] | None = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    rebuilt: RebuiltTurn | None = None
    system_prompt: str = ""
    # Discrete reasoning effort of THIS request (review reasoning_effort,
    # 2026-08-06): output_config.effort (main) → reasoning_effort (backup)
    # → "". Values kept as-is (user decision A). Per-request, so it maps
    # to turns the same way model does (effort_by_index).
    effort: str = ""
    # Lightweight alignment entries (msg_index, content_text, reasoning)
    # extracted by SessionBuilder._release; full messages are dropped
    # after clustering to bound memory on big users.
    _entries: list[tuple[int, str, str]] = field(default_factory=list)
    _msg_count: int = 0

    @property
    def ok(self) -> bool:
        return self.code == 0


def parse_snapshot(key: str, payload: dict[str, Any]) -> Snapshot:
    """Parse one log JSON into a Snapshot with its output rebuilt.

    respose_content comes in two shapes (observed 2026-08-04):
    - list of OpenAI streaming chunks (chat.completion.chunk, e.g. u2)
    - a full non-streamed chat.completion dict (e.g. glm-5.2)
    """
    request_param = payload.get("request_param") or {}
    messages = request_param.get("messages") or []
    tools = request_param.get("tools") or []
    rebuilt = _rebuild_output(payload.get("respose_content"))
    # system_prompt: messages first, request_param.system fallback (N6,
    # review round-3 — ~15% of snapshots carry it only in the field).
    system_text = extract_system_prompt(request_param)
    # reasoning_effort: request-level, two carriers verified across models
    # and response protocols (review reasoning_effort, 2026-08-06):
    # output_config.effort (main, glm/u2/kimi) → reasoning_effort (backup,
    # mostly openai_stream). thinking/enable_thinking are boolean or
    # adaptive configs, not discrete levels — not extracted.
    effort = ""
    output_config = request_param.get("output_config") or {}
    if isinstance(output_config, dict) and output_config.get("effort"):
        effort = str(output_config["effort"])
    elif request_param.get("reasoning_effort"):
        effort = str(request_param["reasoning_effort"])
    return Snapshot(
        key=key,
        user_id=str(payload.get("user_id") or ""),
        trace_id=str(payload.get("trace_id") or ""),
        model=str(payload.get("model") or "").strip(),
        request_time=str(payload.get("request_time") or ""),
        code=int(payload.get("code") or 0),
        messages=messages,
        tools=tools,
        rebuilt=rebuilt,
        system_prompt=system_text,
        effort=effort,
    )


REASONING_KEYS = ("reasoning_content", "reasoning", "reasoning_text", "thinking")


def _rebuild_anthropic_sse(events: list[dict[str, Any]]) -> RebuiltTurn | None:
    """Rebuild the assistant turn from an Anthropic SSE event stream.

    Events: message_start / content_block_start / content_block_delta /
    content_block_stop / message_delta / message_stop. Blocks are keyed by
    index: text blocks aggregate text_delta → answer, thinking blocks
    aggregate thinking_delta → thought, tool_use blocks (declared in
    content_block_start with id+name) aggregate input_json_delta
    partial_json → arguments. stop_reason arrives in message_delta.
    """
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    tool_blocks: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None

    for event in events:
        event_type = event.get("type")
        if event_type == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                index = event.get("index", 0)
                tool_blocks[index] = {
                    "id": block.get("id") or "",
                    "name": block.get("name") or "",
                    "arguments": "",
                }
        elif event_type == "content_block_delta":
            delta = event.get("delta") or {}
            delta_type = delta.get("type")
            index = event.get("index", 0)
            if delta_type == "text_delta":
                text_parts.append(delta.get("text") or "")
            elif delta_type == "thinking_delta":
                thinking_parts.append(delta.get("thinking") or "")
            elif delta_type == "input_json_delta":
                block = tool_blocks.get(index)
                if block is not None:
                    block["arguments"] += delta.get("partial_json") or ""
        elif event_type == "message_delta":
            stop = (event.get("delta") or {}).get("stop_reason")
            if stop:
                finish_reason = stop

    answer = "".join(text_parts)
    thought = "".join(thinking_parts)
    tool_calls = []
    for index in sorted(tool_blocks):
        block = tool_blocks[index]
        raw_arguments = block["arguments"]
        try:
            arguments = json.loads(raw_arguments) if raw_arguments.strip() else {}
        except json.JSONDecodeError:
            # Never silently drop tool arguments: keep the raw string in a
            # fallback key so the loss stays observable (F3, review round-3).
            logger.warning("Anthropic SSE tool_use arguments not valid JSON, keeping raw string")
            arguments = {"_raw_arguments": raw_arguments}
        tool_calls.append(
            {
                "id": block["id"],
                "type": "function",
                "function": {"name": block["name"], "arguments": arguments},
            }
        )
    if not (answer or thought or tool_calls):
        return None
    return RebuiltTurn(answer=answer, thought=thought, tool_calls=tool_calls, finish_reason=finish_reason)


def _extract_reasoning(message: dict[str, Any]) -> str:
    """Extract reasoning text from a message dict.

    Different providers name the field differently (verified across the
    bucket 2026-08-05): glm-5.2/qwen3.7-plus/kimi-k3 use reasoning_content,
    u2/u2-med/u2-tts use reasoning. Anthropic-style messages carry thinking
    blocks inside content.
    """
    for key in REASONING_KEYS:
        value = message.get(key)
        if value:
            return _extract_text(value)
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "thinking":
                text = part.get("thinking") or part.get("text") or ""
                if text:
                    parts.append(_extract_text(text))
        return "".join(parts)
    return ""


def _extract_tool_calls_from_content(content: Any) -> list[dict[str, Any]]:
    """Extract OpenAI-style tool_calls from content blocks (Anthropic style)."""
    if not isinstance(content, list):
        return []
    result = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "tool_use":
            arguments = part.get("input") or {}
            result.append(
                {
                    "id": part.get("id") or "",
                    "type": "function",
                    "function": {"name": part.get("name") or "", "arguments": arguments},
                }
            )
    return result


def _rebuild_output(respose: Any) -> RebuiltTurn | None:
    """Rebuild the final assistant turn from any response shape.

    Three shapes observed in the bucket:
    - list of OpenAI streaming chunks (chat.completion.chunk, e.g. u2)
    - a full non-streamed chat.completion dict (e.g. glm-5.2)
    - an Anthropic SSE event stream (type/message_start/content_block_*,
      used by ~32% of glm snapshots; verified 2026-08-05)
    """
    if isinstance(respose, list) and respose:
        if isinstance(respose[0], dict) and "type" in respose[0] and "choices" not in respose[0]:
            return _rebuild_anthropic_sse(respose)
        rec = reconstruct_final_assistant_message(respose)
        if rec is None:
            return None
        return RebuiltTurn(
            answer=rec.get("content") or "",
            thought=_extract_reasoning(rec),
            tool_calls=rec.get("tool_calls") or [],
            finish_reason=extract_finish_reason(respose),
        )
    if isinstance(respose, dict):
        if respose.get("type") == "message":
            # Anthropic non-streamed full message (verified: 1,456 glm
            # snapshots): content is a block list with text/thinking/
            # tool_use, stop_reason at top level.
            content = respose.get("content") or []
            answer = "".join(
                _extract_text(part.get("text"))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
            thought = "".join(
                _extract_text(part.get("thinking") or part.get("text"))
                for part in content
                if isinstance(part, dict) and part.get("type") == "thinking"
            )
            tool_calls = _extract_tool_calls_from_content(content)
            if not (answer or thought or tool_calls):
                return None
            return RebuiltTurn(
                answer=answer,
                thought=thought,
                tool_calls=tool_calls,
                finish_reason=respose.get("stop_reason"),
            )
        choices = respose.get("choices") or []
        if not choices:
            return None
        message = (choices[0] or {}).get("message") or {}
        if not isinstance(message, dict):
            return None
        return RebuiltTurn(
            answer=_extract_text(message.get("content")),
            thought=_extract_reasoning(message),
            tool_calls=message.get("tool_calls") or [],
            finish_reason=(choices[0] or {}).get("finish_reason"),
        )
    return None


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    parts.append(part.get("text", ""))
                elif part.get("type") == "image_url" or part.get("type") == "image":
                    parts.append("[image]")
                elif part.get("type") == "tool_result":
                    # Anthropic tool_result blocks (role=user) carry the
                    # tool's actual output; dropping them left 88.6% of
                    # User turns empty (review M3, 2026-08-06).
                    result_content = part.get("content") or part.get("text") or ""
                    extracted = _extract_text(result_content)
                    if extracted:
                        parts.append(extracted)
        return "".join(parts)
    return str(content) if content else ""


def _split_user_blocks(content: Any) -> tuple[list[str], str]:
    """Split a user message's content into (tool_result texts, user text).

    Anthropic expresses tool results as user messages with tool_result
    content blocks; OpenAI uses a separate {role: tool} message. Splitting
    normalizes both protocols so tool results land in the Tool field and
    the remaining text stays in User (F1, review round-3).
    """
    if not isinstance(content, list):
        return [], _extract_text(content)
    tool_texts: list[str] = []
    user_parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            extracted = _extract_text(part)
            if extracted:
                user_parts.append(extracted)
            continue
        block_type = part.get("type")
        if block_type == "tool_result":
            result_content = part.get("content") or part.get("text") or ""
            extracted = _extract_text(result_content)
            if extracted:
                tool_texts.append(extracted)
        elif block_type == "text":
            text = part.get("text") or ""
            if text:
                user_parts.append(text)
        elif block_type in ("image_url", "image"):
            user_parts.append("[image]")
    return tool_texts, "".join(user_parts)


# ── clustering by message prefix ─────────────────────────────────────


class SessionBuilder:
    """Accumulate snapshots into sessions by (user_id, message prefix).

    Snapshots are added in request-time order per user. Chains grow
    continuously, so the snapshot that just arrived almost always belongs
    to the most recently touched chain (O(1)); the linear scan over all
    candidate chains is only the fallback. This keeps clustering near
    O(n) instead of O(n²) for users with tens of thousands of snapshots.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, list[Snapshot]] = {}
        self._order: list[str] = []
        self._last_key: str | None = None
        self.duplicates = 0

    def add(self, snapshot: Snapshot) -> None:
        """Route a snapshot into its session chain (or start a new one).

        Returns nothing; use .duplicates / .sessions() for accounting.
        Join rule (M2): a snapshot joins a chain only when it STRICTLY
        contains the chain tail's messages (len > tail). An equal-length
        identical-context snapshot is a duplicate request and is dropped
        (dedupe), not merged into the chain - otherwise independent
        requests with shared context (e.g. same system + first user turn)
        get absorbed into a long session and the session record is
        replaced by the short one.

        After routing, the snapshot's full messages are released (memory:
        big users hold tens of thousands of snapshots; see
        _extract_lightweight) - merge_session reconstructs what it needs
        from the lightweight entries plus a re-read of the latest snapshot.
        """
        # Fast path: the last touched chain, if this snapshot strictly
        # extends it. The new snapshot becomes the chain tail (kept in
        # full); the previous tail is released.
        if self._last_key is not None:
            last = self._sessions[self._last_key][-1]
            if last.user_id == snapshot.user_id and _extends(last.messages, snapshot.messages):
                self._sessions[self._last_key].append(snapshot)
                self._release_old_tail(self._last_key)
                return
        # Slow path: scan candidate chains for strict containment.
        best: str | None = None
        best_cover = -1
        for key in self._order:
            last = self._sessions[key][-1]
            if last.user_id != snapshot.user_id:
                continue
            cover = _prefix_cover(last.messages, snapshot.messages)
            if cover >= len(last.messages) and len(snapshot.messages) > len(last.messages):
                if cover > best_cover:
                    best_cover = cover
                    best = key
        if best is not None:
            self._sessions[best].append(snapshot)
            self._last_key = best
            self._release_old_tail(best)
            return
        # Duplicate: identical context to an existing chain tail.
        for key in self._order:
            last = self._sessions[key][-1]
            if last.user_id != snapshot.user_id:
                continue
            if len(last.messages) == len(snapshot.messages) and _prefix_cover(
                last.messages, snapshot.messages
            ) == len(last.messages):
                self.duplicates += 1
                self._release(snapshot)
                return
        key = f"{snapshot.user_id}:{len(self._order)}"
        self._sessions[key] = [snapshot]
        self._order.append(key)
        self._last_key = key

    def _release_old_tail(self, key: str) -> None:
        """Release the chain's previous tail (it is no longer compared)."""
        if len(self._sessions[key]) >= 2:
            self._release(self._sessions[key][-2])

    @staticmethod
    def _release(snapshot: Snapshot) -> None:
        """Extract lightweight alignment entries, then drop full messages.

        A big user holds 10k+ snapshots each with hundreds/thousands of
        messages; keeping them all in memory peaked at ~47GB (OOM-killed
        on a 54GB box). The lightweight entries carry everything
        merge_session needs except the latest snapshot's context, which
        sync re-reads from disk. Chain tails are kept in full (they are
        compared against incoming snapshots); only replaced tails are
        released.
        """
        if snapshot.messages is None:
            return
        snapshot._msg_count = len(snapshot.messages)
        entries = []
        for msg_index, m in enumerate(snapshot.messages):
            if m.get("role") != "assistant":
                continue
            entries.append(
                (
                    msg_index,
                    _extract_text(m.get("content")),
                    _extract_reasoning(m),
                )
            )
        snapshot._entries = entries
        snapshot.messages = None

    def sessions(self) -> Iterable[list[Snapshot]]:
        for key in self._order:
            yield self._sessions[key]


def _prefix_cover(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> int:
    """Count of leading messages identical between a and b.

    OpenClaw scheduled-task messages (e.g. '[Tue 07:50 GMT+8] [OpenClaw
    heartbeat poll]') carry a timestamp and are rewritten in place on every
    poll, so they are normalized before comparison — otherwise heartbeat
    intervals would break otherwise-continuous chains.
    """
    n = 0
    for x, y in zip(a, b):
        if _compare_key(x) != _compare_key(y):
            break
        n += 1
    return n


def _extends(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> bool:
    """True if b strictly extends a (b contains a's messages, and more)."""
    if len(b) <= len(a):
        return False
    for x, y in zip(a, b):
        if _compare_key(x) != _compare_key(y):
            return False
    return True


_TIMESTAMPED_TASK = re.compile(r"^\[[^\]]*\] \[OpenClaw ")


def _compare_key(message: dict[str, Any]) -> tuple:
    if message.get("role") == "user":
        content = message.get("content")
        if isinstance(content, str) and _TIMESTAMPED_TASK.match(content):
            # Normalize '[<ts>] [OpenClaw xxx ...]' → '[OpenClaw xxx ...]'
            return ("user", _TIMESTAMPED_TASK.sub("[OpenClaw ", content))
    return (message.get("role"), message.get("content"))


# ── session → Unisound record ────────────────────────────────────────


@dataclass(slots=True)
class MergedSession:
    """Final merged session ready for Unisound serialization."""

    user_id: str
    trace_ids: list[str]
    models: list[str]
    system_prompt: str
    tools: list[dict[str, Any]]
    messages: list[dict[str, Any]]  # final conversation (may include the rebuilt last turn)
    thought_by_index: dict[int, str]
    model_by_index: dict[int, str]
    effort_by_index: dict[int, str]
    snapshot_count: int
    failed_snapshots: int

    @property
    def session_id(self) -> str:
        return self.trace_ids[0] if self.trace_ids else self.user_id

    @property
    def final_model(self) -> str:
        return self.models[-1] if self.models else ""


def merge_session(snapshots: list[Snapshot]) -> MergedSession:
    """Merge one session chain into its final conversation + thought map.

    Assumes snapshots are already sorted by request time (caller's duty).
    """
    ok_snapshots = [s for s in snapshots if s.ok]
    if not ok_snapshots:
        ok_snapshots = snapshots
    latest = ok_snapshots[-1]
    messages = [dict(m) for m in latest.messages]
    thought_by_index: dict[int, str] = {}
    model_by_index: dict[int, str] = {}
    effort_by_index: dict[int, str] = {}

    # ── 1. Per-snapshot alignment: every assistant turn gets its source
    # snapshot's model; reasoning-carrying turns also get their thought. ──
    # Reasoning fields live ONLY in the snapshot that produced them: the
    # request context backfill strips them in later snapshots (verified:
    # glm has 77k non-empty reasoning_content across snapshots but almost
    # none in the latest snapshot's messages). Align each snapshot's
    # assistant messages into the final conversation by text; messages
    # with empty content (pure tool-call turns) are located by their
    # position within the snapshot (heartbeat rewrites keep message
    # positions stable, so a small window suffices).
    # Per-turn model coverage for ALL assistant turns (decision #18):
    # the model_by_index map must not be limited to reasoning-carrying
    # turns, otherwise 97.6% of dialog turns end up with an empty model.
    # Snapshots are prefixes of the final conversation with stable message
    # positions (heartbeat rewrites rewrite in place, not shift), so the
    # snapshot-local index maps directly - no per-message search; the
    # fallback text search is bounded to the snapshot's own span (F9).
    # Uses lightweight entries (full messages are released after
    # clustering; see SessionBuilder._release).
    for snap in ok_snapshots:
        span = snap._msg_count if snap.messages is None else len(snap.messages)
        for msg_index, content_text, reasoning in _snapshot_entries(snap):
            if msg_index < len(messages):
                model_by_index.setdefault(msg_index, snap.model)
                # effort belongs to the snapshot that produced the turn
                # (first carrier wins), parallel to model; a later
                # snapshot's effort is ITS OWN request config, not this
                # turn's (review reasoning_effort, 2026-08-06).
                effort_by_index.setdefault(msg_index, snap.effort)
            if not reasoning:
                continue
            idx = msg_index
            if idx >= len(messages) or _extract_text(messages[idx].get("content")) != content_text:
                idx = _find_assistant_index(messages, content_text, end=span)
            if idx is not None and idx < len(messages):
                thought_by_index[idx] = reasoning

    # ── 2. Rebuilt-output alignment (covers turns with no message-level
    # reasoning: pure tool-call turns, the latest snapshot's own output).
    # The aligned turn IS this snapshot's output, so its model is the
    # snapshot's model (the same message in a later snapshot's context is
    # only a backfilled copy and must not override it).
    for snap in ok_snapshots:
        if snap.rebuilt is None:
            continue
        idx = _align_output(messages, snap)
        if idx is not None:
            if snap.rebuilt.thought:
                thought_by_index.setdefault(idx, snap.rebuilt.thought)
            model_by_index[idx] = snap.model
            effort_by_index[idx] = snap.effort
        else:
            # Output not present (e.g. latest snapshot's own output).
            pass
    # Append the latest rebuilt output as the final assistant turn.
    # It is the output of the latest request, so it cannot already be in
    # the request context; a presence check would wrongly drop it whenever
    # the answer text repeats an earlier turn (M1). An empty answer with
    # tool_calls still counts as a turn; a thought-only turn (finish_reason
    # = length with reasoning but truncated/empty answer, review M2) must
    # also survive - dropping it loses 3-5KB of real reasoning per chain.
    last_rebuilt = latest.rebuilt
    if last_rebuilt is not None and (
        last_rebuilt.answer.strip() or last_rebuilt.tool_calls or last_rebuilt.thought.strip()
    ):
        messages.append(
            {
                "role": "assistant",
                "content": last_rebuilt.answer,
                "reasoning_content": last_rebuilt.thought,
                "tool_calls": last_rebuilt.tool_calls,
            }
        )
        thought_by_index[len(messages) - 1] = last_rebuilt.thought
        model_by_index[len(messages) - 1] = latest.model
        effort_by_index[len(messages) - 1] = latest.effort

    models = [s.model for s in ok_snapshots if s.model]
    return MergedSession(
        user_id=latest.user_id,
        trace_ids=[s.trace_id for s in ok_snapshots if s.trace_id],
        models=models,
        system_prompt=latest.system_prompt,
        tools=latest.tools,
        messages=messages,
        thought_by_index=thought_by_index,
        model_by_index=model_by_index,
        effort_by_index=effort_by_index,
        snapshot_count=len(snapshots),
        failed_snapshots=len(snapshots) - len(ok_snapshots),
    )


def _snapshot_entries(snap: Snapshot) -> list[tuple[int, str, str]]:
    """Alignment entries for a snapshot (lightweight post-release, or a
    full scan for snapshots that never went through SessionBuilder)."""
    if snap._entries:
        return snap._entries
    if snap.messages is None:
        return []  # released with no entries (empty context)
    entries = []
    for msg_index, m in enumerate(snap.messages):
        if m.get("role") != "assistant":
            continue
        entries.append(
            (
                msg_index,
                _extract_text(m.get("content")),
                _extract_reasoning(m),
            )
        )
    return entries


def _align_output(messages: list[dict[str, Any]], snap: Snapshot) -> int | None:
    """Locate this snapshot's rebuilt output within the final messages.

    Prefers exact answer-text matching; falls back to tool-call ID matching
    for pure tool-call turns (empty answer, only tool_calls), whose output
    cannot be located by text.
    """
    rebuilt = snap.rebuilt
    if rebuilt is None:
        return None
    start = snap._msg_count if snap.messages is None else len(snap.messages)
    if rebuilt.answer.strip():
        idx = _find_assistant_index(messages, rebuilt.answer, start=start)
        if idx is not None:
            return idx
    ids = sorted(tc.get("id") for tc in rebuilt.tool_calls if tc.get("id"))
    if ids:
        for i in range(start, len(messages)):
            m = messages[i]
            if m.get("role") != "assistant":
                continue
            # Anthropic messages carry tool_use in content blocks, not the
            # OpenAI tool_calls field; without this, pure tool turns never
            # align and fall back to loop-1 attribution (review
            # reasoning_effort_fix, 2026-08-07).
            tool_calls = m.get("tool_calls") or _extract_tool_calls_from_content(m.get("content"))
            m_ids = sorted(tc.get("id") for tc in tool_calls if tc.get("id"))
            if m_ids and m_ids == ids:
                return i
    return None


def _find_assistant_index(
    messages: list[dict[str, Any]], answer: str, start: int = 0, end: int | None = None
) -> int | None:
    """Locate the assistant message whose content equals answer (or prefix).

    Answers are compared whitespace-stripped: pure tool-call turns rebuild as
    '\\n\\n\\n' while the message content is '' (observed for finish_reason
    = tool_calls), and short answers may carry stray newlines.
    """
    upper = len(messages) if end is None else min(end, len(messages))
    probe = _extract_text(answer).strip()
    if not probe:
        return None
    for i in range(max(0, start), upper):
        m = messages[i]
        if m.get("role") != "assistant":
            continue
        content = _extract_text(m.get("content")).strip()
        if content == probe:
            return i
    # prefix fallback for long answers
    short = probe[:120]
    for i in range(max(0, start), upper):
        m = messages[i]
        if m.get("role") != "assistant":
            continue
        content = _extract_text(m.get("content")).strip()
        if content[:120] == short:
            return i
    return None


# ── Unisound serialization (v260804) ─────────────────────────────────


def to_unisound_record(session: MergedSession, work_dir: Path | None = None) -> dict[str, Any]:
    """Serialize a merged session into one Unisound-format record.

    work_dir enables the additive extra-scaffold table (automated LLM
    pipeline output); None uses only the source SCAFFOLDS table.
    """
    dialog = _build_dialog(session)
    query_text = ""
    for m in reversed(session.messages):
        if m.get("role") == "user":
            # Skip tool-result-only user messages (Anthropic protocol):
            # a query is the user's own text, not the tool's output.
            _, user_text = _split_user_blocks(m.get("content"))
            if user_text:
                query_text = user_text
                break
    # Scaffold detection (F12, review round-3): the raw data has no
    # structured scaffold field; the name comes from the system prompt's
    # template head. query_source has no source field to extract from, so
    # it stays empty.
    scaffold = detect_scaffold(session.system_prompt, work_dir)
    # Chosen/Rejected carry the LAST turn's model and reasoning effort
    # (format spec :42, review reasoning_effort 2026-08-06): Model@effort
    # when a level was extracted, Model@default otherwise (user decision B).
    last_assistant = dialog[-1]["Assistant"] if dialog else {}
    final_model = last_assistant.get("model") or session.final_model or "Assistant"
    final_effort = last_assistant.get("reasoning_effort") or ""
    chosen = f"{final_model}@{final_effort}" if final_effort else f"{final_model}@default"
    # The LAST turn's assistant key must equal the answer key (spec
    # :20/:26/:41-42 — "Chosen 的值必须在 dialog[-1] 中出现"); earlier
    # turns keep the "Assistant" key.
    if dialog and "Assistant" in dialog[-1]:
        dialog[-1][chosen] = dialog[-1].pop("Assistant")
    # Format update 2026-08-07 (data_format_unisound v260807):
    # - domain: scaffold OR any tools → GeneralAgent (agentic, no purpose
    #   distinction); otherwise single/multi turn by dialog length
    # - Chosen: dict {effort: answer key} ('default' when no level
    #   extracted); Rejected: answer key string
    # - task_describe: "<model>-api_log" (model = last turn's model)
    domain = "GeneralAgent" if (scaffold or session.tools) else ("单轮" if len(dialog) <= 1 else "多轮")
    task_describe = f"{final_model}-{TASK_DESCRIBE}"
    if _looks_english(query_text):
        task_describe = f"{task_describe}-en"
    return {
        "id": session.session_id,
        "domain": domain,
        "task_describe": task_describe,
        "data_source": DATA_SOURCE,
        "query_source": "",
        "scaffold": scaffold,
        "Chosen": {final_effort or "default": chosen},
        "Rejected": chosen,
        "system_prompt": session.system_prompt,
        "tools": _convert_tools(session.tools),
        "dialog": dialog,
        "ext": {
            "user_id": session.user_id,
            "trace_ids": session.trace_ids,
            "snapshot_count": session.snapshot_count,
            "failed_snapshots": session.failed_snapshots,
        },
    }


def _build_dialog(session: MergedSession) -> list[dict[str, Any]]:
    """Convert the final message sequence into Unisound dialog turns.

    Anchoring: a user/tool message opens a turn; the following assistant
    message fills it (matching existing unisound_export logic).
    """
    turns: list[dict[str, Any]] = []
    pending_anchor: dict[str, Any] | None = None
    reusable_anchor: dict[str, Any] | None = None
    # Unconsumed tool results: a tool result followed by a user interjection
    # (assistant(tc) -> tool -> user -> assistant) must not be dropped by
    # the user anchor replacing the tool anchor. The turn then carries BOTH
    # User and Tool (dual-anchor extension, decision 2026-08-06).
    reusable_tool: list[str] | None = None

    for index, message in enumerate(session.messages):
        role = message.get("role")
        if role in ("system", "developer"):
            continue
        if role == "user":
            # Anthropic user messages may carry tool_result content blocks
            # (the tool's output); split them off so they land in Tool just
            # like the OpenAI {role: tool} message (F1, review round-3).
            tool_texts, user_text = _split_user_blocks(message.get("content"))
            if tool_texts:
                if pending_anchor and pending_anchor["kind"] == "Tool":
                    pending_anchor["Tool"].extend(tool_texts)
                else:
                    pending_anchor = {"kind": "Tool", "Tool": list(tool_texts)}
                reusable_anchor = pending_anchor
                reusable_tool = pending_anchor["Tool"]
            if user_text or not tool_texts:
                if pending_anchor and pending_anchor["kind"] == "User":
                    # A second consecutive user-text message: an earlier
                    # tool result belongs to the previous user turn, not
                    # this one — do not leak it into the next assistant
                    # turn (N5, review round-3).
                    reusable_tool = None
                pending_anchor = {"kind": "User", "User": user_text}
                reusable_anchor = pending_anchor
            continue
        if role == "tool":
            content = _extract_text(message.get("content"))
            if pending_anchor and pending_anchor["kind"] == "Tool":
                pending_anchor["Tool"].append(content)
            else:
                pending_anchor = {"kind": "Tool", "Tool": [content]}
            reusable_anchor = pending_anchor
            reusable_tool = pending_anchor["Tool"]
            continue
        if role != "assistant":
            continue

        anchor = pending_anchor or reusable_anchor
        if anchor is None:
            anchor = {"kind": "User", "User": ""}
        assistant = {
            # Messages carry their own reasoning field for most providers
            # (glm reasoning_content, u2 reasoning); the rebuilt-thought map
            # covers the remaining turns (e.g. pure tool-call turns).
            "thought": _extract_reasoning(message) or session.thought_by_index.get(index, ""),
            "answer": _extract_text(message.get("content")),
            "model": session.model_by_index.get(index, ""),
            # per-turn effort from the producing snapshot's request config
            # (review reasoning_effort, 2026-08-06); "" when absent
            "reasoning_effort": session.effort_by_index.get(index, ""),
        }
        tool_calls = message.get("tool_calls") or _extract_tool_calls_from_content(
            message.get("content")
        )
        if tool_calls:
            assistant["tool_calls"] = _convert_tool_calls(tool_calls)
        turn: dict[str, Any] = {"turn_id": len(turns) + 1, "loss": True}
        if anchor["kind"] == "User":
            turn["User"] = anchor.get("User", "")
            if reusable_tool is not None:
                # user interjected after a tool result: keep both anchors
                turn["Tool"] = reusable_tool
        else:
            turn["Tool"] = anchor.get("Tool", [])
        reusable_tool = None
        turn["Assistant"] = assistant
        turns.append(turn)
        pending_anchor = None
        reusable_anchor = anchor

    if not turns:
        # Degenerate session: rebuild a minimal turn from the final answer.
        last = session.messages[-1] if session.messages else {}
        if last.get("role") == "assistant":
            turns.append(
                {
                    "turn_id": 1,
                    "loss": True,
                    "User": "",
                    "Assistant": {
                        "thought": session.thought_by_index.get(len(session.messages) - 1, ""),
                        "answer": _extract_text(last.get("content")),
                        "model": session.model_by_index.get(len(session.messages) - 1, ""),
                        "reasoning_effort": session.effort_by_index.get(len(session.messages) - 1, ""),
                    },
                }
            )
    return turns


def _convert_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI tool_calls → Unisound {"type": "function", "function": {...}}.

    Unisound requires arguments as an OBJECT (v260804); OpenAI keeps it as a
    JSON string.
    """
    result = []
    for tc in tool_calls:
        fn = tc.get("function") or {}
        raw_arguments = fn.get("arguments") or {}
        if isinstance(raw_arguments, str):
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError:
                # Keep the raw string instead of silently dropping the
                # arguments (F3, review round-3).
                logger.warning("tool_calls arguments not valid JSON, keeping raw string")
                arguments = {"_raw_arguments": raw_arguments}
        else:
            arguments = raw_arguments
        result.append(
            {
                "type": "function",
                "function": {
                    "name": fn.get("name") or "",
                    "arguments": arguments,
                },
            }
        )
    return result


def _convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """request_param.tools → Unisound {name, parameters} list.

    Two shapes verified in the bucket (2026-08-05): OpenAI-style
    {"type": "function", "function": {"name", "parameters"}} (u2 etc.) and
    direct {"name", "description", "input_schema"} (glm-5.2, ~49% of its
    files) - input_schema maps to parameters.
    """
    result = []
    for tool in tools:
        fn = tool.get("function") or {}
        if isinstance(fn, dict) and fn.get("name"):
            name = fn.get("name")
            parameters = fn.get("parameters") or {}
        else:
            name = tool.get("name")
            if not name:
                continue
            parameters = tool.get("input_schema") or tool.get("parameters") or {}
        if isinstance(parameters, str):
            try:
                parameters = json.loads(parameters)
            except json.JSONDecodeError:
                # Keep the raw string instead of silently dropping the
                # parameters (F3, review round-3).
                logger.warning("tool parameters not valid JSON, keeping raw string")
                parameters = {"_raw_parameters": parameters}
        result.append({"name": name, "parameters": parameters})
    return result


def _looks_english(text: str) -> bool:
    """Heuristic: mostly ASCII letters (used for the -en task_describe suffix)."""
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False
    ascii_letters = sum(1 for ch in letters if ord(ch) < 128)
    return ascii_letters / len(letters) >= 0.7
