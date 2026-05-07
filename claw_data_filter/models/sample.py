"""Sample model for raw conversation data."""
import hashlib
import json
from typing import Optional, Any
from datetime import datetime
from pydantic import BaseModel, Field


def extract_messages_from_payload(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract conversation messages from supported payload formats."""
    messages = data.get("messages")

    # u2claw Structure B: messages is a dict wrapper containing the API request params
    if isinstance(messages, dict):
        nested = messages.get("messages")
        if isinstance(nested, list):
            return nested
        return []

    if isinstance(messages, list):
        return messages

    request = data.get("request")
    if isinstance(request, dict):
        body_json = request.get("bodyJson")
        if isinstance(body_json, dict):
            nested_messages = body_json.get("messages")
            if isinstance(nested_messages, list):
                return nested_messages

    return []


def extract_request_body_json(data: dict[str, Any]) -> dict[str, Any]:
    """Extract request body JSON from payload when available."""
    request = data.get("request")
    if isinstance(request, dict):
        body_json = request.get("bodyJson")
        if isinstance(body_json, dict):
            return body_json
    return data if isinstance(data, dict) else {}


def normalize_messages_to_openai(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize supported message formats to an OpenAI-compatible message list."""
    if _detect_format(messages) == "anthropic":
        return _anthropic_to_openai(messages)
    return messages


def extract_normalized_messages_from_payload(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract payload messages and normalize them to OpenAI-compatible format."""
    messages = extract_messages_from_payload(data)
    body_json = extract_request_body_json(data)

    if _payload_looks_anthropic(body_json, messages):
        normalized_messages = _anthropic_to_openai(messages)
    else:
        normalized_messages = normalize_messages_to_openai(messages)

    system_messages = _extract_system_messages_from_payload(body_json)
    return [*system_messages, *normalized_messages]


def extract_normalized_tools_from_payload(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract tool definitions and normalize them to OpenAI-compatible tools."""
    # u2claw Structure B: tools live inside the messages dict wrapper
    messages = data.get("messages")
    if isinstance(messages, dict):
        tools = messages.get("tools")
        if isinstance(tools, list):
            return tools  # Already OpenAI-format

    body_json = extract_request_body_json(data)
    tools = body_json.get("tools")
    if not isinstance(tools, list):
        return []

    if _tools_look_like_openai(tools):
        return tools
    if _tools_look_like_anthropic(tools):
        return _anthropic_tools_to_openai(tools)
    return tools


def extract_normalized_conversation_from_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Extract an OpenAI-compatible conversation payload including tools."""
    conversation = {
        "messages": extract_normalized_messages_from_payload(data),
    }
    tools = extract_normalized_tools_from_payload(data)
    if tools:
        conversation["tools"] = tools
    return conversation


def extract_normalized_user_turns_from_messages(messages: list[dict[str, Any]]) -> list[str]:
    """Extract normalized user turns from already-normalized messages."""
    user_turns: list[str] = []
    for message in messages:
        if message.get("role") != "user":
            continue
        content = _extract_text_content(message.get("content"))
        if content:
            user_turns.append(content)
    return user_turns


def extract_normalized_user_turns_from_payload(data: dict[str, Any]) -> list[str]:
    """Extract normalized user turns directly from a payload."""
    return extract_normalized_user_turns_from_messages(extract_normalized_messages_from_payload(data))


def extract_source_metadata_from_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Extract lightweight source metadata needed by runtime surfaces."""
    request = data.get("request") if isinstance(data.get("request"), dict) else {}
    body_json = request.get("bodyJson") if isinstance(request.get("bodyJson"), dict) else {}
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}

    def first_non_empty(*values: Any) -> Any:
        for value in values:
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return value
        return None

    timestamp_raw = first_non_empty(
        data.get("timestamp"), data.get("created_at"), request.get("timestamp"),
    )
    # Normalise int timestamps (e.g. u2claw ``created_at``) to ISO strings so
    # downstream validators expecting strings don't reject them.
    if isinstance(timestamp_raw, (int, float)):
        from datetime import datetime as dt, timezone
        timestamp_raw = dt.fromtimestamp(timestamp_raw, tz=timezone.utc).isoformat()

    result = {
        "metadata": metadata,
        "timestamp": timestamp_raw,
        "model_requested": first_non_empty(body_json.get("model"), data.get("model"), data.get("model_name")),
        "user_agent": first_non_empty(data.get("user_agent"), request.get("user_agent"), request.get("userAgent")),
        "request_id": first_non_empty(data.get("request_id"), data.get("requestId"), request.get("request_id"), request.get("requestId")),
        "trace_id": first_non_empty(data.get("trace_id"), data.get("traceId"), request.get("trace_id"), request.get("traceId")),
    }
    # u2claw-specific fields
    u2claw_user_id = first_non_empty(data.get("user_id"))
    if u2claw_user_id is not None:
        result["user_id"] = u2claw_user_id
    u2claw_record_id = first_non_empty(data.get("id"))
    if u2claw_record_id is not None:
        result["u2claw_id"] = u2claw_record_id

    # u2claw response metadata (finish_reason + usage)
    response = data.get("response")
    if isinstance(response, list) and response:
        from claw_data_filter.importers.u2claw_response import (
            extract_finish_reason,
            extract_usage,
        )
        fr = extract_finish_reason(response)
        if fr is not None:
            result["u2claw_finish_reason"] = fr
        usage = extract_usage(response)
        if usage is not None:
            result["u2claw_usage"] = usage

    return {key: value for key, value in result.items() if value not in (None, {}, [])}


def extract_source_locator_from_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Extract source locator fields when present in payload metadata."""
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    request = data.get("request") if isinstance(data.get("request"), dict) else {}

    def get_value(name: str) -> Any:
        if name in data:
            return data.get(name)
        if name in metadata:
            return metadata.get(name)
        return request.get(name)

    return {
        "items_path": get_value("items_path"),
        "source_path": get_value("source_path"),
        "line_number": get_value("line_number"),
        "byte_offset": get_value("byte_offset"),
        "source_fingerprint": get_value("source_fingerprint"),
    }


def has_empty_response(messages: list[dict[str, Any]]) -> bool:
    """Return True when imported messages contain user input but no assistant reply."""
    has_user = False
    has_assistant = False

    for message in messages:
        role = message.get("role")
        if role == "user":
            if _extract_text_content(message.get("content")):
                has_user = True
        elif role == "assistant":
            has_assistant = True

    return has_user and not has_assistant


def generate_sample_uid(data: dict[str, Any]) -> str:
    """Generate a stable, collision-resistant sample uid from raw payload."""
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()



def count_user_episodes(messages: list[dict[str, Any]]) -> int:
    """Count user episodes that contain at least one assistant or tool response."""
    normalized = extract_normalized_messages(messages)
    episode_count = 0
    current_user_active = False
    current_has_response = False

    for message in normalized:
        role = message.get("role")
        if role == "system":
            continue
        if role == "user":
            user_text = _extract_text_content(message.get("content"))
            if user_text:
                if current_user_active and current_has_response:
                    episode_count += 1
                current_user_active = True
                current_has_response = False
            continue
        if role in {"assistant", "tool"} and current_user_active:
            current_has_response = True

    if current_user_active and current_has_response:
        episode_count += 1

    return episode_count


def count_assistant_response_units(messages: list[dict[str, Any]]) -> int:
    """Count assistant response units separated by tool-result or user feedback blocks."""
    normalized = extract_normalized_messages(messages)
    response_count = 0
    current_user_active = False
    assistant_open = False

    for message in normalized:
        role = message.get("role")
        if role == "system":
            continue
        if role == "user":
            if assistant_open:
                response_count += 1
                assistant_open = False
            user_text = _extract_text_content(message.get("content"))
            if user_text:
                current_user_active = True
            continue
        if role == "assistant" and current_user_active:
            if assistant_open:
                response_count += 1
            assistant_open = True
            continue
        if role == "tool" and assistant_open:
            response_count += 1
            assistant_open = False

    if assistant_open:
        response_count += 1

    return response_count


def extract_normalized_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize a raw message list without a full payload wrapper."""
    if _detect_format(messages) == "anthropic":
        return _anthropic_to_openai(messages)
    return messages


def _detect_format(messages: list) -> str:
    """检测消息格式：返回 'openai' 或 'anthropic'"""
    for msg in messages:
        if msg.get("role") == "tool":
            return "openai"
        content = msg.get("content", [])
        if isinstance(content, list):
            for c in content:
                if isinstance(c, dict):
                    if c.get("type") == "tool_result":
                        return "anthropic"
                    if c.get("type") == "tool_use":
                        return "anthropic"
    return "openai"


def _payload_looks_anthropic(body_json: dict[str, Any], messages: list[dict[str, Any]]) -> bool:
    """Detect Anthropic-style payloads using request-level fields and message blocks."""
    if not isinstance(body_json, dict):
        return False

    if "system" in body_json:
        return True

    tools = body_json.get("tools")
    if isinstance(tools, list) and _tools_look_like_anthropic(tools):
        return True

    return _detect_format(messages) == "anthropic"


def _extract_system_messages_from_payload(body_json: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize payload-level system prompts to OpenAI system messages."""
    if not isinstance(body_json, dict) or "system" not in body_json:
        return []

    system_value = body_json.get("system")
    if isinstance(system_value, str):
        return [{"role": "system", "content": system_value}] if system_value else []

    if isinstance(system_value, dict):
        text = system_value.get("text") if system_value.get("type") == "text" else _extract_text_content(system_value)
        return [{"role": "system", "content": text}] if text else []

    if isinstance(system_value, list):
        text_parts: list[str] = []
        for part in system_value:
            if isinstance(part, str) and part:
                text_parts.append(part)
            elif isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                text_parts.append(part["text"])
        if text_parts:
            return [{"role": "system", "content": "\n\n".join(text_parts)}]

    return []


def _tools_look_like_openai(tools: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(tool, dict) and (tool.get("type") == "function" or "function" in tool)
        for tool in tools
    )


def _tools_look_like_anthropic(tools: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(tool, dict) and "name" in tool and "input_schema" in tool
        for tool in tools
    )


def _anthropic_tools_to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        result.append(
            {
                "type": "function",
                "function": {
                    "name": tool.get("name"),
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
        )
    return result


def _anthropic_to_openai(messages: list) -> list:
    """将 Anthropic 格式转换为 OpenAI 格式"""
    import json
    result = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content", [])

        if role == "user" and isinstance(content, list):
            tool_results = [c for c in content if c.get("type") == "tool_result"]
            text_parts = [c.get("text") for c in content if c.get("type") == "text" and c.get("text")]

            # 先输出 tool 消息
            for tr in tool_results:
                result.append({
                    "role": "tool",
                    "tool_call_id": tr.get("tool_use_id"),
                    "content": tr.get("content", "")
                })
            # 再输出 user 消息（只保留 text 部分）
            if text_parts:
                result.append({"role": "user", "content": "".join(text_parts)})
        elif role == "assistant" and isinstance(content, list):
            # Handle assistant with tool_use blocks
            tool_uses = [c for c in content if c.get("type") == "tool_use"]
            text_parts = [c.get("text") for c in content if c.get("type") == "text" and c.get("text")]

            if tool_uses:
                # Convert tool_use to OpenAI tool_calls format
                tool_calls = []
                for tu in tool_uses:
                    tool_calls.append({
                        "id": tu.get("id"),
                        "type": "function",
                        "function": {
                            "name": tu.get("name"),
                            "arguments": json.dumps(tu.get("input", {}))
                        }
                    })
                result.append({
                    "role": "assistant",
                    "content": "".join(text_parts) if text_parts else None,
                    "tool_calls": tool_calls
                })
            else:
                # No tool_use, just pass through as text
                result.append({
                    "role": "assistant",
                    "content": "".join(text_parts)
                })
        else:
            result.append(msg)
    return result


def _extract_text_content(content: Any) -> str:
    """Extract text from content field.

    Handles two formats:
    - Plain string: "Hello"
    - List of content parts: [{"type": "text", "text": "Hello"}, ...]
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    parts.append(part.get("text", ""))
                elif part.get("type") == "image_url":
                    parts.append("[image]")
        return "".join(parts)
    return str(content) if content else ""


def _append_u2claw_final_assistant(
    data: dict[str, Any], messages: list[dict[str, Any]]
) -> None:
    """Reconstruct the final assistant message from u2claw streaming chunks.

    Appends the reconstructed message to *messages* in-place if:
    - The payload carries a u2claw ``response`` field (list of streaming chunks).
    - The reconstruction produces a non-empty assistant message.
    - The *messages* list does NOT already contain a matching assistant turn
      (defensive deduplication — see below).

    Deduplication strategy
    ----------------------
    u2claw conversations often end with either::

        (a)  ... → assistant   ← last message IS assistant
        (b)  ... → assistant(tool_calls) → tool  ← last message is tool

    In case (a) we compare text content prefixes.  In case (b) we compare
    tool-call IDs between the reconstructed assistant and the last assistant
    already present in *messages* (which may be at position -2).

    This function is a no-op for non-u2claw payloads (no ``response`` field).
    """
    response = data.get("response")
    if not isinstance(response, list) or not response:
        return

    from claw_data_filter.importers.u2claw_response import (
        reconstruct_final_assistant_message,
    )

    reconstructed = reconstruct_final_assistant_message(response)
    if reconstructed is None:
        return

    # ── Find the last assistant in messages (not necessarily at the end) ──
    last_assistant: dict[str, Any] | None = None
    for msg in reversed(messages):
        if msg.get("role") == "assistant":
            last_assistant = msg
            break

    if last_assistant is None:
        messages.append(reconstructed)
        return

    # ── Case (b): tool-call-based dedup ──
    recon_tc_ids = _tool_call_ids(reconstructed)
    existing_tc_ids = _tool_call_ids(last_assistant)
    if recon_tc_ids and existing_tc_ids and recon_tc_ids == existing_tc_ids:
        return

    # ── Case (a): text-content-based dedup ──
    existing_content = last_assistant.get("content")
    new_content = reconstructed.get("content")
    if isinstance(existing_content, str) and isinstance(new_content, str):
        existing_prefix = existing_content.strip()[:120]
        new_prefix = new_content.strip()[:120]
        if existing_prefix and new_prefix and existing_prefix == new_prefix:
            return

    messages.append(reconstructed)


def _tool_call_ids(assistant_msg: dict[str, Any]) -> tuple[str, ...]:
    """Return a stable, sort-order-independent tuple of tool-call IDs."""
    tool_calls = assistant_msg.get("tool_calls")
    if not isinstance(tool_calls, list) or not tool_calls:
        return ()
    ids = [tc.get("id") for tc in tool_calls if tc.get("id")]
    return tuple(sorted(ids))


def extract_import_fields_from_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Extract import-time fields without constructing a Pydantic Sample model."""
    messages = extract_normalized_messages_from_payload(data)
    normalized_tools = extract_normalized_tools_from_payload(data)

    # ── u2claw: reconstruct the final assistant turn from streaming chunks ──
    _append_u2claw_final_assistant(data, messages)

    normalized_user_turns = extract_normalized_user_turns_from_messages(messages)
    source_metadata = extract_source_metadata_from_payload(data)
    source_locator = extract_source_locator_from_payload(data)

    user_query = ""
    for message in reversed(messages):
        if message.get("role") == "user":
            user_query = _extract_text_content(message.get("content"))
            break

    assistant_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for message in messages:
        if message.get("role") != "assistant":
            continue
        content = _extract_text_content(message.get("content"))
        if content:
            assistant_parts.append(content)
        message_tool_calls = message.get("tool_calls")
        if isinstance(message_tool_calls, list):
            tool_calls.extend(message_tool_calls)

    assistant_response = "\n".join(assistant_parts)

    expected_episode_judgment_count = count_user_episodes(messages)
    expected_response_judgment_count = count_assistant_response_units(messages)
    expected_judgment_count = expected_episode_judgment_count + expected_response_judgment_count
    num_turns = expected_episode_judgment_count

    if tool_calls:
        num_tool_calls = len(tool_calls)
    else:
        num_tool_calls = sum(1 for message in messages if message.get("role") == "tool")

    has_error = False
    for message in messages:
        if message.get("role") != "tool":
            continue
        content = _extract_text_content(message.get("content"))
        if content and ("error" in content.lower() or "exception" in content.lower()):
            has_error = True
            break

    return {
        "sample_uid": generate_sample_uid(data),
        "raw_json": data,
        "normalized_messages": messages,
        "normalized_tools": normalized_tools,
        "normalized_user_turns": normalized_user_turns,
        "source_metadata": source_metadata,
        "items_path": source_locator["items_path"],
        "source_path": source_locator["source_path"],
        "line_number": source_locator["line_number"],
        "byte_offset": source_locator["byte_offset"],
        "source_fingerprint": source_locator["source_fingerprint"],
        "user_query": user_query,
        "assistant_response": assistant_response,
        "message_count": len(messages),
        "num_turns": num_turns,
        "expected_judgment_count": expected_judgment_count,
        "expected_response_judgment_count": expected_response_judgment_count,
        "expected_episode_judgment_count": expected_episode_judgment_count,
        "num_tool_calls": num_tool_calls,
        "empty_response": has_empty_response(messages),
        "has_error": has_error,
    }


class Sample(BaseModel):
    """Represents a single agent conversation sample."""

    id: Optional[int] = None
    sample_uid: str = ""
    raw_json: dict[str, Any] = Field(default_factory=dict)
    normalized_messages: list[dict[str, Any]] = Field(default_factory=list)
    normalized_tools: list[dict[str, Any]] = Field(default_factory=list)
    normalized_user_turns: list[str] = Field(default_factory=list)
    source_metadata: dict[str, Any] = Field(default_factory=dict)
    items_path: str | None = None
    source_path: str | None = None
    line_number: int | None = None
    byte_offset: int | None = None
    source_fingerprint: str | None = None
    user_query: str = ""
    assistant_response: str = ""
    message_count: int = 0
    num_turns: int = 0
    expected_judgment_count: int = 0
    expected_response_judgment_count: int = 0
    expected_episode_judgment_count: int = 0
    num_tool_calls: int = 0
    empty_response: bool = False
    has_error: bool = False
    imported_at: datetime = Field(default_factory=datetime.now)

    @classmethod
    def from_dict(cls, data: dict) -> "Sample":
        """Parse from OpenAI or Anthropic format dict.

        Automatically detects and converts Anthropic format to OpenAI.
        Input format:
        {
            "messages": [
                {"role": "system", "content": "..."},
                {"role": "user", "content": "..."},
                {"role": "assistant", "content": "...", "tool_calls": [...]},
                {"role": "tool", "content": "...", "tool_call_id": "..."},
                ...
            ]
        }
        """
        return cls(**extract_import_fields_from_payload(data))