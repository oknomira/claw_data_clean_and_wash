"""U2Claw response chunk reconstruction.

Converts u2claw's streaming response chunks (the ``response`` field) into a
single OpenAI-compatible assistant message suitable for appending to
``normalized_messages``.

The ``response`` field is a list of OpenAI streaming completion chunks.
Content, reasoning_content, and tool_calls are spread across multiple chunks
and must be aggregated into a single coherent assistant message.
"""

from __future__ import annotations

from typing import Any


def reconstruct_final_assistant_message(
    response_chunks: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Reconstruct the final assistant message from streaming response chunks.

    Args:
        response_chunks: A list of OpenAI-compatible streaming completion
            chunks (the u2claw ``response`` field).

    Returns:
        An OpenAI-format assistant message dict, or ``None`` if no meaningful
        content was found in the chunks::

            {
                "role": "assistant",
                "content": "<aggregated text>" | None,
                "reasoning_content": "<aggregated reasoning>" | None,
                "tool_calls": [<merged tool calls>] | None,
            }

    Edge cases handled:
    - Empty / missing response field → returns ``None``
    - Chunks with only role delta → skipped
    - Usage-only terminal chunks (choices=[]) → skipped
    - reasoning_content spread across chunks → concatenated in order
    - tool_calls split across chunks with incremental index → merged by index
    """
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_by_index: dict[int, dict[str, Any]] = {}

    for chunk in response_chunks:
        choices = chunk.get("choices") or []
        if not choices:
            continue

        delta = choices[0].get("delta") or {}

        # Collect textual content
        c = delta.get("content")
        if isinstance(c, str) and c:
            content_parts.append(c)

        # Collect reasoning content (may appear in any chunk)
        rc = delta.get("reasoning_content")
        if isinstance(rc, str) and rc:
            reasoning_parts.append(rc)

        # Collect and merge tool calls by index
        tc_list = delta.get("tool_calls") or []
        for tc in tc_list:
            idx = tc.get("index", 0)
            if idx not in tool_calls_by_index:
                tool_calls_by_index[idx] = {
                    "id": tc.get("id"),
                    "type": tc.get("type", "function"),
                    "function": {"name": None, "arguments": ""},
                }

            entry = tool_calls_by_index[idx]
            if tc.get("id"):
                entry["id"] = tc["id"]
            if tc.get("type"):
                entry["type"] = tc["type"]

            func = tc.get("function") or {}
            if func.get("name"):
                entry["function"]["name"] = func["name"]
            if func.get("arguments"):
                entry["function"]["arguments"] += func["arguments"]

    # Assemble the result — only include keys with actual values so
    # downstream consumers (e.g. message.get("tool_calls", [])) are not
    # tripped up by None-valued keys.
    result: dict[str, Any] = {"role": "assistant"}

    content = "".join(content_parts) or None
    reasoning = "".join(reasoning_parts) or None

    sorted_calls = [
        tool_calls_by_index[i] for i in sorted(tool_calls_by_index)
    ]

    if content:
        result["content"] = content
    else:
        result["content"] = None

    if reasoning:
        result["reasoning_content"] = reasoning
    else:
        result["reasoning_content"] = None

    if sorted_calls:
        result["tool_calls"] = sorted_calls
    # else: omit "tool_calls" key entirely — many consumers use
    #       .get("tool_calls", []) without guarding against None

    # Return None if EVERY field is empty
    if not any(
        (content, reasoning, sorted_calls)
    ):
        return None

    return result


def extract_finish_reason(
    response_chunks: list[dict[str, Any]],
) -> str | None:
    """Extract the finish_reason from the last meaningful chunk.

    Returns ``None`` if the response is empty or no chunk carries a
    finish_reason.
    """
    if not isinstance(response_chunks, list) or not response_chunks:
        return None
    for chunk in reversed(response_chunks):
        choices = chunk.get("choices") or []
        if choices:
            fr = choices[0].get("finish_reason")
            if fr:
                return fr
    return None


def extract_usage(
    response_chunks: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Extract token usage from the response chunks.

    Usage typically appears in the last chunk.
    """
    if not isinstance(response_chunks, list) or not response_chunks:
        return None
    for chunk in reversed(response_chunks):
        usage = chunk.get("usage")
        if usage:
            return usage
    return None
