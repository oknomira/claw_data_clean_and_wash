"""Tests for the incremental pipeline service."""

from __future__ import annotations

import gzip
import io
import json
import tarfile
from pathlib import Path

import pytest
from click.testing import CliRunner

import claw_data_filter.pipeline.service as pipeline_service_module
from claw_data_filter.cli import cli
from claw_data_filter.pipeline.config import PipelineConfig
from claw_data_filter.pipeline.service import PipelineService


def _write_unisound_config(config_path: Path) -> None:
    config_path.write_text(
        json.dumps(
            {
                "domain": "Agent",
                "task_describe": "pipeline_test",
                "data_source": "pipeline_test_source",
                "default_answer_key": "Assistant",
                "id_strategy": "source_metadata_then_sample_uid",
                "preserve_extensions": True,
                "preserve_round_feedback": True,
                "preserve_conversation": True,
                "task_describe_en_suffix": False,
                "turn_feedback_field": "round_feedback",
                "think_split_strategy": "tag",
                "english_detection_mode": "simple",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def _build_config(
    *,
    source_dir: Path,
    unpack_dir: Path,
    work_dir: Path,
    db_path: Path,
    export_dir: Path,
    log_dir: Path,
    unisound_config_path: Path,
    session_merge_enabled: bool = False,
    round_feedback_enabled: bool = False,
) -> PipelineConfig:
    return PipelineConfig.model_validate(
        {
            "paths": {
                "source_dir": source_dir,
                "unpack_dir": unpack_dir,
                "work_dir": work_dir,
                "db_path": db_path,
                "export_dir": export_dir,
                "log_dir": log_dir,
            },
            "import": {
                "workers": 1,
                "chunk_size": 16,
                "skip_errors": False,
            },
            "session_merge": {
                "enabled": session_merge_enabled,
            },
            "round_feedback": {
                "enabled": round_feedback_enabled,
                "workers": 1,
                "batch_size": 4,
            },
            "export": {
                "response_progress_rate": None,
                "user_satisfied_rate": None,
                "user_negative_feedback_rate": None,
                "empty_response": False,
                "num_turns_min": None,
                "session_merge_keep": None,
                "session_merge_status": None,
                "has_error": None,
                "keep_intermediate": True,
                "unisound_config_path": unisound_config_path,
            },
        }
    )


def _items_payload(lines: list[str] | None = None) -> bytes:
    payload_lines = lines or [
        json.dumps(
            {
                "messages": [
                    {"role": "system", "content": "You are a helper."},
                    {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": "world"},
                ],
                "metadata": {"id": "sample-1"},
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "messages": [
                    {"role": "user", "content": "next"},
                    {"role": "assistant", "content": "done"},
                ],
                "metadata": {"id": "sample-2"},
            },
            ensure_ascii=False,
        ),
    ]
    return ("\n".join(payload_lines) + "\n").encode("utf-8")


def _write_nested_archive(archive_path: Path, items_bytes: bytes | None = None) -> None:
    payload = items_bytes or _items_payload()
    gzip_buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=gzip_buffer, mode="wb") as gz_handle:
        gz_handle.write(payload)

    inner_tar_buffer = io.BytesIO()
    with tarfile.open(fileobj=inner_tar_buffer, mode="w") as inner_tar:
        info = tarfile.TarInfo(name="nested/items.jsonl.gz")
        payload = gzip_buffer.getvalue()
        info.size = len(payload)
        inner_tar.addfile(info, io.BytesIO(payload))

    with tarfile.open(archive_path, mode="w") as outer_tar:
        inner_payload = inner_tar_buffer.getvalue()
        info = tarfile.TarInfo(name="bundle/inner.tar")
        info.size = len(inner_payload)
        outer_tar.addfile(info, io.BytesIO(inner_payload))


def _malformed_items_payload() -> bytes:
    return _items_payload(
        [
            json.dumps(
                {
                    "messages": [
                        {"role": "user", "content": "valid"},
                        {"role": "assistant", "content": "ok"},
                    ],
                    "metadata": {"id": "valid-1"},
                },
                ensure_ascii=False,
            ),
            "{bad json",
        ]
    )


def _write_toml_config(config_path: Path, paths: dict[str, Path], unisound_config_path: Path) -> None:
    config_path.write_text(
        "\n".join(
            [
                "[paths]",
                f'source_dir = "{paths["source_dir"]}"',
                f'unpack_dir = "{paths["unpack_dir"]}"',
                f'work_dir = "{paths["work_dir"]}"',
                f'db_path = "{paths["db_path"]}"',
                f'export_dir = "{paths["export_dir"]}"',
                f'log_dir = "{paths["log_dir"]}"',
                "",
                "[import]",
                "workers = 1",
                "chunk_size = 16",
                "skip_errors = false",
                "",
                "[session_merge]",
                "enabled = false",
                "",
                "[round_feedback]",
                "enabled = false",
                "workers = 1",
                "batch_size = 4",
                "",
                "[export]",
                "response_progress_rate = \"\"",
                "user_satisfied_rate = \"\"",
                "user_negative_feedback_rate = \"\"",
                "keep_intermediate = true",
                f'unisound_config_path = "{unisound_config_path}"',
            ]
        ),
        encoding="utf-8",
    )


def test_pipeline_service_runs_once_and_exports_incremental_files(tmp_path: Path):
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)

    archive_path = source_dir / "incremental_bundle.tar"
    _write_nested_archive(archive_path)

    service = PipelineService(
        _build_config(
            source_dir=source_dir,
            unpack_dir=unpack_dir,
            work_dir=work_dir,
            db_path=db_path,
            export_dir=export_dir,
            log_dir=log_dir,
            unisound_config_path=unisound_config_path,
        )
    )
    try:
        summary = service.run_once()
        assert summary["status"] == "completed"
        assert summary["processed_files"] == 1
        assert summary["imported_samples"] == 2
        assert summary["exported_samples"] == 2
        assert summary["exported_files"] == 1
        assert summary["unisound_files"] == 1

        exported_feedback = sorted(export_dir.glob("*.openai_round_feedback.jsonl"))
        exported_unisound = sorted(export_dir.glob("*.unisound.jsonl"))
        assert len(exported_feedback) == 1
        assert len(exported_unisound) == 1
        assert len(exported_feedback[0].read_text(encoding="utf-8").splitlines()) == 2
        assert len(exported_unisound[0].read_text(encoding="utf-8").splitlines()) == 2

        run_samples_row = service.store.conn.execute("SELECT COUNT(*) FROM pipeline_run_samples").fetchone()
        assert run_samples_row is not None
        run_samples = run_samples_row[0]
        assert run_samples == 2
        source_status = service.store.conn.execute(
            "SELECT status, imported_samples FROM pipeline_source_files WHERE source_path = ?",
            [str(archive_path)],
        ).fetchone()
        assert source_status == ("exported", 2)
        run_file_status = service.store.conn.execute(
            "SELECT status, qualified_samples FROM pipeline_run_files"
        ).fetchone()
        assert run_file_status == ("exported", 2)
    finally:
        service.close()


def test_pipeline_service_skips_unchanged_archives_on_second_run(tmp_path: Path):
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)

    archive_path = source_dir / "incremental_bundle.tar"
    _write_nested_archive(archive_path)

    config = _build_config(
        source_dir=source_dir,
        unpack_dir=unpack_dir,
        work_dir=work_dir,
        db_path=db_path,
        export_dir=export_dir,
        log_dir=log_dir,
        unisound_config_path=unisound_config_path,
    )

    service = PipelineService(config)
    try:
        first_summary = service.run_once()
        second_summary = service.run_once()
        assert first_summary["imported_samples"] == 2
        assert second_summary["imported_samples"] == 0
        assert second_summary["processed_files"] == 0
        assert second_summary["exported_samples"] == 0
    finally:
        service.close()


def test_pipeline_service_ignores_hidden_temp_archives_in_source_dir(tmp_path: Path):
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)

    archive_path = source_dir / "incremental_bundle.tar"
    _write_nested_archive(archive_path)
    (source_dir / ".unirouter-temp-test.gz").write_bytes(b"not a pipeline source archive")

    service = PipelineService(
        _build_config(
            source_dir=source_dir,
            unpack_dir=unpack_dir,
            work_dir=work_dir,
            db_path=db_path,
            export_dir=export_dir,
            log_dir=log_dir,
            unisound_config_path=unisound_config_path,
        )
    )
    try:
        summary = service.run_once()
        assert summary["status"] == "completed"
        assert summary["processed_files"] == 1
        processed_sources = service.store.conn.execute(
            "SELECT source_name FROM pipeline_source_files ORDER BY source_name"
        ).fetchall()
        assert processed_sources == [("incremental_bundle.tar",)]
    finally:
        service.close()


def test_pipeline_run_cli_loads_toml_and_executes(tmp_path: Path):
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"
    config_path = tmp_path / "pipeline.toml"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)
    _write_nested_archive(source_dir / "cli_bundle.tar")
    _write_toml_config(
        config_path,
        {
            "source_dir": source_dir,
            "unpack_dir": unpack_dir,
            "work_dir": work_dir,
            "db_path": db_path,
            "export_dir": export_dir,
            "log_dir": log_dir,
        },
        unisound_config_path,
    )

    runner = CliRunner()
    result = runner.invoke(cli, ["pipeline-run", "--config", str(config_path)], obj={})

    assert result.exit_code == 0
    assert "Pipeline Run Summary" in result.output
    assert "imported_samples: 2" in result.output


def test_pipeline_service_bootstraps_empty_runtime_directories(tmp_path: Path):
    source_dir = tmp_path / "source"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    source_dir.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)
    _write_nested_archive(source_dir / "cold_start.tar")

    service = PipelineService(
        _build_config(
            source_dir=source_dir,
            unpack_dir=unpack_dir,
            work_dir=work_dir,
            db_path=db_path,
            export_dir=export_dir,
            log_dir=log_dir,
            unisound_config_path=unisound_config_path,
        )
    )
    try:
        summary = service.run_once()
        assert summary["status"] == "completed"
        assert db_path.exists()
        for path in (unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
            assert path.exists()
    finally:
        service.close()


def test_pipeline_service_skips_overlapping_run_with_lock(tmp_path: Path):
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)
    _write_nested_archive(source_dir / "locked.tar")

    service = PipelineService(
        _build_config(
            source_dir=source_dir,
            unpack_dir=unpack_dir,
            work_dir=work_dir,
            db_path=db_path,
            export_dir=export_dir,
            log_dir=log_dir,
            unisound_config_path=unisound_config_path,
        )
    )
    try:
        with service._pipeline_run_lock("lock-holder"):
            summary = service.run_once()
        assert summary["status"] == "skipped"
        assert summary["processed_files"] == 0
        run_row = service.store.conn.execute(
            "SELECT status, error_message FROM pipeline_runs WHERE run_id = ?",
            [summary["run_id"]],
        ).fetchone()
        assert run_row == ("skipped", "another pipeline run is already in progress")
    finally:
        service.close()


def test_pipeline_service_skip_errors_uses_importer_semantics(tmp_path: Path):
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)
    _write_nested_archive(source_dir / "skip_errors.tar", _malformed_items_payload())

    config = _build_config(
        source_dir=source_dir,
        unpack_dir=unpack_dir,
        work_dir=work_dir,
        db_path=db_path,
        export_dir=export_dir,
        log_dir=log_dir,
        unisound_config_path=unisound_config_path,
    )
    config.import_settings.skip_errors = True

    service = PipelineService(config)
    try:
        summary = service.run_once()
        assert summary["status"] == "completed"
        assert summary["imported_samples"] == 1
        assert summary["exported_samples"] == 1
    finally:
        service.close()


def test_pipeline_service_retries_failed_archive_on_next_run(tmp_path: Path, monkeypatch):
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)
    archive_path = source_dir / "retry.tar"
    _write_nested_archive(archive_path)

    config = _build_config(
        source_dir=source_dir,
        unpack_dir=unpack_dir,
        work_dir=work_dir,
        db_path=db_path,
        export_dir=export_dir,
        log_dir=log_dir,
        unisound_config_path=unisound_config_path,
    )

    service = PipelineService(config)
    original_extract = service._extract_items_jsonl
    calls = {"count": 0}

    def flaky_extract(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("temporary extract failure")
        return original_extract(*args, **kwargs)

    monkeypatch.setattr(service, "_extract_items_jsonl", flaky_extract)
    try:
        with pytest.raises(RuntimeError, match="temporary extract failure"):
            service.run_once()
        source_status = service.store.conn.execute(
            "SELECT status FROM pipeline_source_files WHERE source_path = ?",
            [str(archive_path)],
        ).fetchone()
        assert source_status == ("failed",)
        summary = service.run_once()
        assert summary["status"] == "completed"
        assert summary["imported_samples"] == 2
    finally:
        service.close()


def test_pipeline_service_skips_same_fingerprint_when_processing(tmp_path: Path):
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)

    archive_path = source_dir / "processing.tar"
    _write_nested_archive(archive_path)

    service = PipelineService(
        _build_config(
            source_dir=source_dir,
            unpack_dir=unpack_dir,
            work_dir=work_dir,
            db_path=db_path,
            export_dir=export_dir,
            log_dir=log_dir,
            unisound_config_path=unisound_config_path,
        )
    )
    try:
        stat = archive_path.stat()
        fingerprint = service._fingerprint_file(archive_path, stat.st_size, stat.st_mtime_ns)
        service.store.conn.execute(
            """
            INSERT INTO pipeline_source_files (
                source_path, source_name, size_bytes, mtime_ns, fingerprint, status,
                last_seen_at, last_run_id, imported_samples
            ) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, ?)
            """,
            [str(archive_path), archive_path.name, stat.st_size, stat.st_mtime_ns, fingerprint, "processing", "existing-run", 0],
        )

        summary = service.run_once()
        assert summary["processed_files"] == 0
        assert summary["imported_samples"] == 0
    finally:
        service.close()


def test_pipeline_service_marks_file_failed_when_export_fails(tmp_path: Path, monkeypatch):
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)
    archive_path = source_dir / "export_fail.tar"
    _write_nested_archive(archive_path)

    service = PipelineService(
        _build_config(
            source_dir=source_dir,
            unpack_dir=unpack_dir,
            work_dir=work_dir,
            db_path=db_path,
            export_dir=export_dir,
            log_dir=log_dir,
            unisound_config_path=unisound_config_path,
        )
    )

    def raise_export_error(*args, **kwargs):
        raise RuntimeError("unisound export failed")

    monkeypatch.setattr(pipeline_service_module, "convert_unisound_file", raise_export_error)

    try:
        with pytest.raises(RuntimeError, match="unisound export failed"):
            service.run_once()

        run_file_row = service.store.conn.execute(
            "SELECT status, error_message FROM pipeline_run_files"
        ).fetchone()
        assert run_file_row == ("failed", "unisound export failed")

        source_file_row = service.store.conn.execute(
            "SELECT status, error_message FROM pipeline_source_files WHERE source_path = ?",
            [str(archive_path)],
        ).fetchone()
        assert source_file_row == ("failed", "unisound export failed")
    finally:
        service.close()


def test_pipeline_processes_jsonl_source(tmp_path: Path):
    """Pipeline discovers and imports a bare .jsonl source file directly."""
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)

    # Write a u2claw-format JSONL file with response chunks
    jsonl_path = source_dir / "u2claw_data_2026-04-20_to_2026-04-21.jsonl"
    sample = {
        "id": 8001,
        "user_id": 42,
        "model_name": "test-model",
        "created_at": "2026-04-20T01:00:47+00:00",
        "messages": [
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        ],
        "response": [
            {
                "choices": [{"delta": {"content": "Hi there!"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 15},
            },
        ],
    }
    jsonl_path.write_text(json.dumps(sample, ensure_ascii=False) + "\n", encoding="utf-8")

    service = PipelineService(
        _build_config(
            source_dir=source_dir,
            unpack_dir=unpack_dir,
            work_dir=work_dir,
            db_path=db_path,
            export_dir=export_dir,
            log_dir=log_dir,
            unisound_config_path=unisound_config_path,
            session_merge_enabled=False,
            round_feedback_enabled=False,
        )
    )
    try:
        summary = service.run_once()

        # Verify import
        assert summary["imported_samples"] == 1
        assert summary["processed_files"] == 1

        # Verify state: JSONL source should have extracted_dir=NULL, items_paths=[source]
        source_row = service.store.conn.execute(
            "SELECT source_path, status, extracted_dir, items_paths, imported_samples "
            "FROM pipeline_source_files WHERE source_name = ?",
            [jsonl_path.name],
        ).fetchone()
        assert source_row is not None
        assert source_row[1] == "exported"
        assert source_row[2] is None  # extracted_dir is NULL for JSONL
        items = json.loads(source_row[3])
        assert len(items) == 1
        assert items[0].endswith(".jsonl")

        # Verify sample content
        sample_row = service.store.conn.execute(
            "SELECT message_count, normalized_messages_json, source_metadata_json "
            "FROM samples LIMIT 1"
        ).fetchone()
        assert sample_row[0] == 3  # system + user + reconstructed assistant
        msgs = json.loads(sample_row[1]) if isinstance(sample_row[1], str) else sample_row[1]
        assert msgs[-1]["role"] == "assistant"
        assert msgs[-1]["content"] == "Hi there!"

        # Verify finish_reason in metadata
        meta = json.loads(sample_row[2]) if isinstance(sample_row[2], str) else sample_row[2]
        assert meta.get("u2claw_finish_reason") == "stop"
        assert meta.get("u2claw_usage") == {"total_tokens": 15}

    finally:
        service.close()


def test_jsonl_source_incremental_only_processes_new_files(tmp_path: Path):
    """Second pipeline run on JSONL sources imports only newly added files."""
    source_dir = tmp_path / "source"
    unpack_dir = tmp_path / "unpack"
    work_dir = tmp_path / "work"
    db_path = tmp_path / "db" / "pipeline.duckdb"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"
    unisound_config_path = tmp_path / "unisound_config.json"

    for path in (source_dir, unpack_dir, work_dir, export_dir, log_dir, db_path.parent):
        path.mkdir(parents=True, exist_ok=True)
    _write_unisound_config(unisound_config_path)

    def _write_jsonl(name: str, sample_id: int):
        (source_dir / name).write_text(
            json.dumps({
                "id": sample_id, "user_id": 1, "model_name": "t",
                "created_at": "2026-04-20T01:00:47+00:00",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "q"}]}],
                "response": [
                    {"choices": [{"delta": {"content": "a"}, "finish_reason": "stop"}]}
                ],
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    # First run: one file
    _write_jsonl("day1.jsonl", 1001)
    service = PipelineService(
        _build_config(
            source_dir=source_dir, unpack_dir=unpack_dir, work_dir=work_dir,
            db_path=db_path, export_dir=export_dir, log_dir=log_dir,
            unisound_config_path=unisound_config_path,
            session_merge_enabled=False, round_feedback_enabled=False,
        )
    )
    try:
        s1 = service.run_once()
        assert s1["imported_samples"] == 1
        assert s1["processed_files"] == 1
    finally:
        service.close()

    # Second run: add a new file
    _write_jsonl("day2.jsonl", 1002)
    service2 = PipelineService(
        _build_config(
            source_dir=source_dir, unpack_dir=unpack_dir, work_dir=work_dir,
            db_path=db_path, export_dir=export_dir, log_dir=log_dir,
            unisound_config_path=unisound_config_path,
            session_merge_enabled=False, round_feedback_enabled=False,
        )
    )
    try:
        s2 = service2.run_once()
        # Should only process the new file
        assert s2["imported_samples"] == 1
        assert s2["processed_files"] == 1
    finally:
        service2.close()