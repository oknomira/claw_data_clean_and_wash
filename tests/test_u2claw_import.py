"""Integration tests for u2claw data import into DuckDB."""

import json
import os
import tempfile
from pathlib import Path

import pytest

from claw_data_filter.importers.jsonl_importer import JSONLImporter
from claw_data_filter.models.sample import (
    extract_import_fields_from_payload,
)
from claw_data_filter.storage.duckdb_store import DuckDBStore

FIXTURE_DIR = Path(__file__).resolve().parent / "data" / "u2claw"


def _load_fixture(name: str) -> dict:
    with open(FIXTURE_DIR / name, encoding="utf-8") as f:
        return json.load(f)


# ── Payload extraction tests ─────────────────────────────────────────


class TestU2ClawPayloadExtraction:
    """Test extract_import_fields_from_payload with u2claw fixtures."""

    @pytest.mark.parametrize("fixture_file", [
        f for f in os.listdir(FIXTURE_DIR)
        if f.endswith(".json") and f != "manifest.json"
    ])
    def test_extract_produces_valid_sample(self, fixture_file):
        rec = _load_fixture(fixture_file)
        fields = extract_import_fields_from_payload(rec)

        # Required fields
        assert fields["sample_uid"], "sample_uid must not be empty"
        assert isinstance(fields["normalized_messages"], list)
        assert isinstance(fields["normalized_tools"], list)
        assert isinstance(fields["normalized_user_turns"], list)
        assert isinstance(fields["source_metadata"], dict)
        assert fields["message_count"] > 0

    def test_structure_a_no_tools(self):
        """Structure A (flat list) has no tools wrapper."""
        rec = _load_fixture("sample_01_id4975.json")
        msgs = rec.get("messages")
        assert isinstance(msgs, list)
        fields = extract_import_fields_from_payload(rec)
        assert fields["normalized_tools"] == []

    def test_structure_b_with_tools(self):
        """Structure B (dict wrapper) extracts tools from messages.tools."""
        rec = _load_fixture("sample_05_id7430.json")
        msgs = rec.get("messages")
        assert isinstance(msgs, dict)
        fields = extract_import_fields_from_payload(rec)
        assert len(fields["normalized_tools"]) > 0

    def test_last_message_is_assistant_after_reconstruction(self):
        """After reconstruction, the last message should be assistant."""
        rec = _load_fixture("sample_03_id4967.json")
        fields = extract_import_fields_from_payload(rec)
        last = fields["normalized_messages"][-1]
        assert last["role"] == "assistant"
        assert last.get("content") or last.get("tool_calls"), \
            "Reconstructed assistant must have content or tool_calls"

    def test_empty_response_no_append(self):
        """Empty response field should NOT append an assistant message."""
        rec = _load_fixture("sample_12_id4985.json")
        resp = rec.get("response")
        assert resp is None or resp == []
        fields = extract_import_fields_from_payload(rec)
        last = fields["normalized_messages"][-1]
        assert last["role"] != "assistant", \
            "Empty response should not add an assistant"

    def test_with_images_does_not_crash(self):
        """Base64 images in user content should be handled gracefully."""
        rec = _load_fixture("sample_09_id5219.json")
        fields = extract_import_fields_from_payload(rec)
        assert fields["sample_uid"]

    def test_length_truncated_handled(self):
        """finish_reason=length should not cause errors."""
        rec = _load_fixture("sample_11_id5022.json")
        fields = extract_import_fields_from_payload(rec)
        assert fields["message_count"] == 7  # 6 original + 1 reconstructed

    def test_no_duplicate_assistant_when_tool_ending(self):
        """Assistant with tool_calls followed by tool result must not duplicate.

        Scenario: messages = [user, assistant(tool_calls), tool]
        Response chunks reconstruct the SAME tool-calling assistant.
        The dedup logic must detect this via matching tool_call IDs and
        NOT append a duplicate assistant after the tool message.
        """
        payload = {
            "messages": [
                {"role": "system", "content": "You are helpful."},
                {"role": "user", "content": [{"type": "text", "text": "search for cats"}]},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "call_abc", "type": "function",
                         "function": {"name": "search", "arguments": '{"q":"cats"}'}}
                    ],
                },
                {"role": "tool", "content": "3 results found", "tool_call_id": "call_abc"},
            ],
            "response": [
                {"choices": [{"delta": {"tool_calls": [
                    {"index": 0, "id": "call_abc", "type": "function",
                     "function": {"name": "search", "arguments": '{"q":"cats"}'}}
                ]}}]},
            ],
        }
        fields = extract_import_fields_from_payload(payload)
        # Should be 4 messages (system, user, assistant, tool) — no duplicate
        norm_msgs = fields["normalized_messages"]
        assert len(norm_msgs) == 4, \
            f"Expected 4 messages, got {len(norm_msgs)}: {[m['role'] for m in norm_msgs]}"
        assert norm_msgs[-1]["role"] == "tool", \
            f"Last message should be tool, got {norm_msgs[-1]['role']}"
        # Verify the lone assistant has the correct tool_call
        asst_count = sum(1 for m in norm_msgs if m["role"] == "assistant")
        assert asst_count == 1, \
            f"Should have exactly 1 assistant, got {asst_count}"

    def test_no_duplicate_assistant_text_ending(self):
        """Assistant with text content at end must not be duplicated."""
        payload = {
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "hello"}]},
                {"role": "assistant", "content": "Hi there! How can I help?"},
            ],
            "response": [
                {"choices": [{"delta": {"content": "Hi there! How can I help?"}}]},
            ],
        }
        fields = extract_import_fields_from_payload(payload)
        norm_msgs = fields["normalized_messages"]
        assert len(norm_msgs) == 2, \
            f"Expected 2 messages, got {len(norm_msgs)}"

    def test_derived_fields(self):
        """Derived fields like num_turns, expected_judgment_count are computed."""
        rec = _load_fixture("sample_06_id7440.json")
        fields = extract_import_fields_from_payload(rec)
        assert fields["num_turns"] > 0
        assert fields["expected_judgment_count"] > 0


# ── Import integration tests ──────────────────────────────────────────


class TestU2ClawImport:
    """End-to-end import with JSONLImporter and DuckDB."""

    @pytest.fixture
    def db_path(self, tmp_path):
        return tmp_path / "test_u2claw.duckdb"

    def _import_fixtures(self, importer, fixture_names):
        """Import fixtures via import_lines_with_summary (bypasses path check)."""
        lines = []
        for name in fixture_names:
            rec = _load_fixture(name)
            lines.append(json.dumps(rec, ensure_ascii=False))
        return importer.import_lines_with_summary(
            iter(lines), skip_errors=True, workers=1,
        )

    def test_import_structure_a(self, db_path):
        """Structure A records import and land in DuckDB correctly."""
        importer = JSONLImporter(db_path)
        try:
            summary = self._import_fixtures(
                importer,
                ["sample_01_id4975.json", "sample_03_id4967.json"],
            )
            assert summary.imported_count == 2
        finally:
            importer.close()

        store = DuckDBStore(db_path)
        total = store.conn.execute(
            "SELECT COUNT(*) FROM samples"
        ).fetchone()[0]
        assert total == 2

    def test_import_structure_b(self, db_path):
        """Structure B records import correctly."""
        importer = JSONLImporter(db_path)
        try:
            summary = self._import_fixtures(
                importer,
                ["sample_05_id7430.json", "sample_07_id7431.json"],
            )
            assert summary.imported_count == 2
        finally:
            importer.close()

        store = DuckDBStore(db_path)
        uid = extract_import_fields_from_payload(
            _load_fixture("sample_05_id7430.json")
        )["sample_uid"]
        row = store.conn.execute(
            "SELECT sample_uid, message_count, num_tool_calls, empty_response "
            "FROM samples WHERE sample_uid = ?", [uid],
        ).fetchone()
        assert row is not None
        assert row[1] == 3  # 2 original + 1 reconstructed assistant
        assert row[3] is False  # not empty_response

    def test_import_mixed_formats(self, db_path):
        """Mixed Structure A and B in same file imports correctly."""
        importer = JSONLImporter(db_path)
        try:
            summary = self._import_fixtures(
                importer,
                [
                    "sample_01_id4975.json",   # Structure A
                    "sample_05_id7430.json",   # Structure B
                    "sample_09_id5219.json",   # Structure A with images
                ],
            )
            assert summary.imported_count == 3
        finally:
            importer.close()

    def test_import_derived_fields(self, db_path):
        """Derived fields are computed and written correctly."""
        importer = JSONLImporter(db_path)
        try:
            self._import_fixtures(importer, ["sample_06_id7440.json"])
        finally:
            importer.close()

        store = DuckDBStore(db_path)
        row = store.conn.execute(
            "SELECT num_turns, expected_judgment_count, "
            "expected_response_judgment_count, expected_episode_judgment_count, "
            "empty_response FROM samples LIMIT 1"
        ).fetchone()
        assert row[0] > 0, f"num_turns should be > 0, got {row[0]}"
        assert row[1] > 0, f"expected_judgment_count should be > 0, got {row[1]}"
        assert row[4] is False

    def test_empty_response_sample_import(self, db_path):
        """Empty response sample lands with correct flags."""
        importer = JSONLImporter(db_path)
        uid = extract_import_fields_from_payload(
            _load_fixture("sample_12_id4985.json")
        )["sample_uid"]
        try:
            self._import_fixtures(importer, ["sample_12_id4985.json"])
        finally:
            importer.close()

        store = DuckDBStore(db_path)
        row = store.conn.execute(
            "SELECT empty_response, num_turns FROM samples WHERE sample_uid = ?",
            [uid],
        ).fetchone()
        assert row is not None

    def test_normalized_messages_json_is_valid(self, db_path):
        """normalized_messages_json column must contain rebuild assistant."""
        importer = JSONLImporter(db_path)
        rec = _load_fixture("sample_03_id4967.json")
        uid = extract_import_fields_from_payload(rec)["sample_uid"]
        try:
            self._import_fixtures(importer, ["sample_03_id4967.json"])
        finally:
            importer.close()

        store = DuckDBStore(db_path)
        row = store.conn.execute(
            "SELECT normalized_messages_json FROM samples WHERE sample_uid = ?",
            [uid],
        ).fetchone()
        msgs = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        assert msgs[-1]["role"] == "assistant", \
            "Last message must be reconstructed assistant"
        assert msgs[-1].get("content") or msgs[-1].get("tool_calls"), \
            "Reconstructed assistant must have content or tool_calls"
