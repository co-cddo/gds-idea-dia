"""Tests for dia.cli — CLI entry point."""

import re
from importlib.metadata import version
from unittest.mock import patch

import boto3
import pytest
from gds_idea_cdk_constructs import DeploymentEnvironment
from typer.testing import CliRunner

from dia.cli import app
from dia.naming import Names

runner = CliRunner()

DEV_NAMES = Names(DeploymentEnvironment.DEVELOPMENT)
PROD_NAMES = Names(DeploymentEnvironment.PRODUCTION)


# ---------------------------------------------------------------------------
# version
# ---------------------------------------------------------------------------


def test_version_flag():
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert version("dia") in result.output


def test_version_short_flag():
    result = runner.invoke(app, ["-v"])

    assert result.exit_code == 0
    assert "dia" in result.output


def test_no_args_shows_help():
    result = runner.invoke(app, [])

    assert result.exit_code == 0 or result.exit_code == 2
    assert "Department Intelligence Agent" in result.output


def test_help_flag():
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "Print version and exit" in result.output


# ---------------------------------------------------------------------------
# ledger list
# ---------------------------------------------------------------------------


def test_ledger_list_shows_records():
    mock_records = [
        {
            "document_key": "test-source#docs/a.pdf#v1",
            "source_name": "test-source",
            "processed_at": "2026-07-20T10:00:00+00:00",
            "code_version": "0.1.9",
        },
        {
            "document_key": "test-source#docs/b.pdf#v2",
            "source_name": "test-source",
            "processed_at": "2026-07-20T10:01:00+00:00",
            "code_version": "0.1.9",
        },
    ]

    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.list_records.return_value = mock_records

        result = runner.invoke(app, ["ledger", "list", "--source", "test-source"])

    assert result.exit_code == 0
    assert "Source: test-source" in result.output
    assert "Count:  2" in result.output
    assert "docs/a.pdf" in result.output
    assert "docs/b.pdf" in result.output


def test_ledger_list_empty_source():
    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.list_records.return_value = []

        result = runner.invoke(app, ["ledger", "list", "--source", "empty-source"])

    assert result.exit_code == 0
    assert "No records found" in result.output


# ---------------------------------------------------------------------------
# ledger clear
# ---------------------------------------------------------------------------


def test_ledger_clear_dry_run():
    mock_records = [
        {"document_key": "src#a.pdf#v1", "source_name": "src"},
        {"document_key": "src#b.pdf#v1", "source_name": "src"},
    ]

    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.list_records.return_value = mock_records

        result = runner.invoke(app, ["ledger", "clear", "--source", "src", "--dry-run"])

    assert result.exit_code == 0
    assert "Would delete 2 records" in result.output
    assert "Run without --dry-run" in result.output


def test_ledger_clear_source():
    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.clear.return_value = 5

        result = runner.invoke(app, ["ledger", "clear", "--source", "test-source"])

    assert result.exit_code == 0
    assert "Deleted 5 records" in result.output
    assert "test-source" in result.output


def test_ledger_clear_all():
    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.clear_all.return_value = 12

        result = runner.invoke(app, ["ledger", "clear", "--all"])

    assert result.exit_code == 0
    assert "Deleted 12 records" in result.output


def test_ledger_clear_all_dry_run():
    mock_records = [
        {"document_key": "text#source-a#a.pdf#v1", "source_name": "source-a"},
        {"document_key": "text#source-b#b.pdf#v1", "source_name": "source-b"},
    ]

    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.list_all_records.return_value = mock_records
        mock_cls.return_value.list_records.side_effect = lambda source: [
            r for r in mock_records if r["source_name"] == source
        ]

        result = runner.invoke(app, ["ledger", "clear", "--all", "--dry-run"])

    assert result.exit_code == 0
    assert "Would delete 2 records" in result.output
    assert "Run without --dry-run" in result.output


def test_ledger_clear_requires_source_or_all():
    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger"),
    ):
        result = runner.invoke(app, ["ledger", "clear"])

    assert result.exit_code == 1
    assert "Provide --source" in result.output


# ---------------------------------------------------------------------------
# ledger clone
# ---------------------------------------------------------------------------


def test_ledger_clone_writes_records_to_file(tmp_path):
    mock_records = [
        {
            "document_key": "text#source-a#docs/a.pdf#v1",
            "source_name": "source-a",
            "processed_at": "2026-07-20T10:00:00+00:00",
            "code_version": "0.1.9",
        },
        {
            "document_key": "text#source-b#docs/b.pdf#v2",
            "source_name": "source-b",
            "processed_at": "2026-07-20T10:01:00+00:00",
            "code_version": "0.1.9",
        },
    ]

    target = str(tmp_path / "ledger.json")

    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.list_all_records.return_value = mock_records

        result = runner.invoke(app, ["ledger", "clone", "--to", target])

    assert result.exit_code == 0
    assert "Cloned 2 records" in result.output

    # Verify the file is valid JsonFileLedger format
    import json

    data = json.loads((tmp_path / "ledger.json").read_text())
    assert "text#source-a#docs/a.pdf#v1" in data
    assert "text#source-b#docs/b.pdf#v2" in data
    # document_key should NOT be stored inside the record dict
    assert "document_key" not in data["text#source-a#docs/a.pdf#v1"]


def test_ledger_clone_default_path(tmp_path, monkeypatch):
    """With no --to, defaults to output/ledger.json (relative to cwd)."""
    monkeypatch.chdir(tmp_path)

    mock_records = [
        {
            "document_key": "text#src#a.pdf#v1",
            "source_name": "src",
            "processed_at": "2026-07-20T10:00:00+00:00",
            "code_version": "0.1.9",
        },
    ]

    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.list_all_records.return_value = mock_records

        result = runner.invoke(app, ["ledger", "clone"])

    assert result.exit_code == 0
    assert "Cloned 1 records" in result.output
    assert "output/ledger.json" in result.output
    assert (tmp_path / "output" / "ledger.json").exists()


def test_ledger_clone_overwrites_existing_file(tmp_path):
    """Cloning replaces the target file entirely — it does not merge."""
    import json

    target = tmp_path / "ledger.json"
    # Pre-populate with a stale local record that is NOT in DynamoDB
    existing = {
        "graph#stale-source#report.pdf#v1": {
            "source_name": "stale-source",
            "processed_at": "2026-07-01T00:00:00+00:00",
            "code_version": "0.1.0",
        }
    }
    target.write_text(json.dumps(existing))

    mock_records = [
        {
            "document_key": "text#my-source#docs/a.pdf#v1",
            "source_name": "my-source",
            "processed_at": "2026-07-20T10:00:00+00:00",
            "code_version": "0.1.9",
        },
    ]

    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.list_all_records.return_value = mock_records

        result = runner.invoke(app, ["ledger", "clone", "--to", str(target)])

    assert result.exit_code == 0
    assert "Cloned 1 records" in result.output

    data = json.loads(target.read_text())
    # Stale record is gone, only the freshly cloned record remains
    assert "graph#stale-source#report.pdf#v1" not in data
    assert "text#my-source#docs/a.pdf#v1" in data


def test_ledger_clone_empty_table():
    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.list_all_records.return_value = []

        result = runner.invoke(app, ["ledger", "clone", "--to", "/tmp/x.json"])

    assert result.exit_code == 0
    assert "No records found" in result.output


def test_ledger_clone_creates_parent_directories(tmp_path):
    mock_records = [
        {
            "document_key": "text#src#a.pdf#v1",
            "source_name": "src",
            "processed_at": "2026-07-20T10:00:00+00:00",
            "code_version": "0.1.9",
        },
    ]

    target = str(tmp_path / "nested" / "dir" / "ledger.json")

    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_cls,
    ):
        mock_cls.return_value.list_all_records.return_value = mock_records

        result = runner.invoke(app, ["ledger", "clone", "--to", target])

    assert result.exit_code == 0
    assert "Cloned 1 records" in result.output

    import json
    from pathlib import Path

    data = json.loads(Path(target).read_text())
    assert "text#src#a.pdf#v1" in data


# ---------------------------------------------------------------------------
# extract-text
# ---------------------------------------------------------------------------


def _make_data_source(prefix="docs/"):
    from dia.document_types import DocumentType
    from dia.types import DataSource

    return DataSource(
        name="test-source",
        document_type=DocumentType.BUSINESS_CASE,
        bucket="test-bucket",
        prefix=prefix,
    )


def _make_refs(n: int):
    from dia.types import DocumentReference

    return [
        DocumentReference(key=f"docs/doc{i}.pdf", content_type="application/pdf", version=f"v{i}") for i in range(n)
    ]


def _make_result(**overrides):
    from dia.pipeline import TextExtractionResult

    defaults = {"total": 3, "processed": 3, "skipped": 0, "failed": 0}
    defaults.update(overrides)
    return TextExtractionResult(**defaults)


def test_extract_text_execute_and_live_mutually_exclusive():
    result = runner.invoke(app, ["extract-text", "--source", "test-source", "--execute", "--live"])

    assert result.exit_code == 1
    assert "mutually exclusive" in result.output


def test_extract_text_inmemory_ledger_requires_execute():
    result = runner.invoke(app, ["extract-text", "--source", "test-source", "--inmemory-ledger"])

    assert result.exit_code == 1
    assert "--inmemory-ledger is only valid with --execute" in result.output


def test_extract_text_unknown_source():
    with patch("dia.sources.known.get_source", side_effect=KeyError("test-source")):
        result = runner.invoke(app, ["extract-text", "--source", "unknown-source"])

    assert result.exit_code == 1
    assert "Unknown source" in result.output


def test_extract_text_preview_shows_counts():
    data_source = _make_data_source()
    refs = _make_refs(5)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.ledger.file.JsonFileLedger") as mock_ledger_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_ledger_cls.return_value.get_unprocessed.return_value = refs[:2]

        result = runner.invoke(app, ["extract-text", "--source", "test-source"])

    assert result.exit_code == 0
    assert "Listing documents... 5 found" in result.output
    assert "Checking ledger (output/ledger.json)... 3 already done, 2 to extract" in result.output
    assert "--execute" in result.output
    assert "--live" in result.output


def test_extract_text_preview_suggests_ledger_clone_when_nothing_done():
    data_source = _make_data_source()
    refs = _make_refs(5)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.ledger.file.JsonFileLedger") as mock_ledger_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_ledger_cls.return_value.get_unprocessed.return_value = refs

        result = runner.invoke(app, ["extract-text", "--source", "test-source"])

    assert result.exit_code == 0
    assert "Tip: run `dia ledger clone` to seed from production." in result.output


def test_extract_text_preview_with_force_ignores_ledger():
    data_source = _make_data_source()
    refs = _make_refs(4)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.ledger.file.JsonFileLedger") as mock_ledger_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--force"])

    assert result.exit_code == 0
    assert "To extract: 4 (--force: ignoring ledger)" in result.output
    # Ledger should never be consulted when --force is set
    mock_ledger_cls.return_value.get_unprocessed.assert_not_called()


def test_extract_text_departments_without_metadata_errors():
    data_source = _make_data_source()
    refs = _make_refs(3)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
    ):
        mock_source_cls.return_value.list_documents.return_value = refs

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--departments", "HMRC"])

    assert result.exit_code == 1
    assert "does not support department filtering" in result.output


def test_extract_text_departments_filters_refs():
    from dia.metadata.models import DocumentMetadata
    from dia.metadata.provider import MetadataProvider

    data_source = _make_data_source()
    refs = _make_refs(3)
    lookup = {
        "docs/doc0.pdf": DocumentMetadata(department="HMRC"),
        "docs/doc1.pdf": DocumentMetadata(department="DfE"),
    }
    metadata = MetadataProvider(lookup)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=metadata),
        patch("dia.ledger.file.JsonFileLedger") as mock_ledger_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_ledger_cls.return_value.get_unprocessed.side_effect = lambda r, *_: r

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--departments", "HMRC"])

    assert result.exit_code == 0
    assert "Listing documents... 3 found" in result.output
    assert "After department filter: 1 (removed 2)" in result.output


def test_extract_text_shows_metadata_load_progress():
    from dia.metadata.models import DocumentMetadata
    from dia.metadata.provider import MetadataProvider

    data_source = _make_data_source()
    refs = _make_refs(3)
    metadata = MetadataProvider({"docs/doc0.pdf": DocumentMetadata(department="HMRC")})

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=metadata),
        patch("dia.ledger.file.JsonFileLedger") as mock_ledger_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_ledger_cls.return_value.get_unprocessed.return_value = refs

        result = runner.invoke(app, ["extract-text", "--source", "test-source"])

    assert result.exit_code == 0
    assert "Loading metadata... 1 entries loaded" in result.output


def test_extract_text_shows_no_metadata_configured():
    data_source = _make_data_source()
    refs = _make_refs(2)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.ledger.file.JsonFileLedger") as mock_ledger_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_ledger_cls.return_value.get_unprocessed.return_value = refs

        result = runner.invoke(app, ["extract-text", "--source", "test-source"])

    assert result.exit_code == 0
    assert "Loading metadata... none configured" in result.output


def test_extract_text_execute_uses_local_writer_and_file_ledger():
    data_source = _make_data_source()
    refs = _make_refs(3)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.ledger.file.JsonFileLedger") as mock_ledger_cls,
        patch("dia.pipeline.TextExtractionRunner") as mock_runner_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_runner_cls.return_value.run.return_value = _make_result()

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--execute"])

    assert result.exit_code == 0
    mock_ledger_cls.assert_called_once_with("output/ledger.json")
    _, kwargs = mock_runner_cls.call_args
    assert kwargs["force"] is False
    assert "Processed: 3" in result.output


def test_extract_text_execute_inmemory_ledger():
    data_source = _make_data_source()
    refs = _make_refs(2)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.ledger.memory.InMemoryLedger") as mock_ledger_cls,
        patch("dia.ledger.file.JsonFileLedger") as mock_file_ledger_cls,
        patch("dia.pipeline.TextExtractionRunner") as mock_runner_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_runner_cls.return_value.run.return_value = _make_result(total=2, processed=2)

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--execute", "--inmemory-ledger"])

    assert result.exit_code == 0
    mock_ledger_cls.assert_called_once()
    mock_file_ledger_cls.assert_not_called()


def test_extract_text_execute_force_passed_to_runner():
    data_source = _make_data_source()
    refs = _make_refs(2)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.ledger.file.JsonFileLedger"),
        patch("dia.pipeline.TextExtractionRunner") as mock_runner_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_runner_cls.return_value.run.return_value = _make_result(total=2, processed=2)

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--execute", "--force"])

    assert result.exit_code == 0
    _, kwargs = mock_runner_cls.call_args
    assert kwargs["force"] is True


def test_extract_text_live_prompts_and_aborts_on_no():
    data_source = _make_data_source()
    refs = _make_refs(3)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.cli_helpers.current_names", return_value=PROD_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_ledger_cls,
        patch("dia.writers.s3.S3OutputWriter"),
        patch("dia.pipeline.TextExtractionRunner") as mock_runner_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_ledger_cls.return_value.get_unprocessed.return_value = refs

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--live"], input="n\n")

    assert result.exit_code == 0
    assert "About to process 3 documents" in result.output
    assert "Aborted." in result.output
    mock_runner_cls.return_value.run.assert_not_called()


def test_extract_text_live_yes_skips_confirmation():
    data_source = _make_data_source()
    refs = _make_refs(2)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.cli_helpers.current_names", return_value=PROD_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_ledger_cls,
        patch("dia.writers.s3.S3OutputWriter"),
        patch("dia.pipeline.TextExtractionRunner") as mock_runner_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_ledger_cls.return_value.get_unprocessed.return_value = refs
        mock_runner_cls.return_value.run.return_value = _make_result(total=2, processed=2)

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--live", "--yes"])

    assert result.exit_code == 0
    mock_runner_cls.return_value.run.assert_called_once()
    assert "Processed: 2" in result.output


def test_extract_text_live_force_shows_reprocess_warning():
    data_source = _make_data_source()
    refs = _make_refs(5)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.cli_helpers.current_names", return_value=PROD_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_ledger_cls,
        patch("dia.writers.s3.S3OutputWriter"),
        patch("dia.pipeline.TextExtractionRunner") as mock_runner_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_runner_cls.return_value.run.return_value = _make_result(total=5, processed=5)

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--live", "--force", "--yes"])

    assert result.exit_code == 0
    assert "About to REPROCESS 5 documents (ignoring ledger)" in result.output
    mock_ledger_cls.return_value.get_unprocessed.assert_not_called()


def test_extract_text_live_nothing_to_do():
    data_source = _make_data_source()
    refs = _make_refs(2)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.cli_helpers.current_names", return_value=PROD_NAMES),
        patch("dia.ledger.dynamodb.DynamoDBLedger") as mock_ledger_cls,
        patch("dia.writers.s3.S3OutputWriter"),
        patch("dia.pipeline.TextExtractionRunner") as mock_runner_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_ledger_cls.return_value.get_unprocessed.return_value = []

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--live"])

    assert result.exit_code == 0
    assert "Nothing to do." in result.output
    mock_runner_cls.return_value.run.assert_not_called()


def test_extract_text_reports_failed_keys():
    data_source = _make_data_source()
    refs = _make_refs(2)

    with (
        patch("dia.sources.known.get_source", return_value=data_source),
        patch("dia.sources.s3.S3DocumentSource") as mock_source_cls,
        patch("dia.metadata.load_metadata", return_value=None),
        patch("dia.ledger.file.JsonFileLedger"),
        patch("dia.pipeline.TextExtractionRunner") as mock_runner_cls,
    ):
        mock_source_cls.return_value.list_documents.return_value = refs
        mock_runner_cls.return_value.run.return_value = _make_result(
            total=2, processed=1, failed=1, failed_keys=["docs/doc1.pdf"]
        )

        result = runner.invoke(app, ["extract-text", "--source", "test-source", "--execute"])

    assert result.exit_code == 0
    assert "Failed:    1" in result.output
    assert "Failed keys: docs/doc1.pdf" in result.output


# ---------------------------------------------------------------------------
# dia pipeline ledger
# ---------------------------------------------------------------------------


@pytest.fixture
def pipeline_ledger():
    """The pipeline ledger, in a moto table, for commands that read it as dev."""
    from moto import mock_aws

    from dia.pipeline_ledger import DynamoLedger

    with mock_aws():
        boto3.client("dynamodb", region_name="eu-west-2").create_table(
            TableName="dia-pipeline-ledger-dev",
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ledger = DynamoLedger(boto3.resource("dynamodb", region_name="eu-west-2").Table("dia-pipeline-ledger-dev"))
        with patch("dia.cli_helpers.current_names", return_value=DEV_NAMES):
            yield ledger


def _ledger_records():
    from dia.pipeline_ledger import LedgerRecord, Stage

    version = "2026-11-24T10:15:00Z"
    return [
        LedgerRecord.done(
            "gats_business_cases", Stage.TEXT, "files/a.pdf", version, code_version="1.0", output_location="s3://o/a"
        ),
        LedgerRecord.failed(
            "gats_business_cases", Stage.TEXT, "files/b.pdf", version, code_version="1.0", reason="no text found"
        ),
        LedgerRecord.done("gats_business_cases", Stage.CHUNK, "files/a.pdf", version, code_version="1.0"),
        LedgerRecord.done("other", Stage.TEXT, "files/z.pdf", version, code_version="1.0"),
    ]


def test_pipeline_ledger_list_shows_a_stages_records_and_failure_reasons(pipeline_ledger):
    pipeline_ledger.record(_ledger_records())

    result = runner.invoke(app, ["pipeline", "ledger", "list", "--source", "gats_business_cases", "--stage", "text"])

    assert result.exit_code == 0
    assert "Table:  dia-pipeline-ledger-dev" in result.output
    assert "Count:  2" in result.output
    assert "done   files/a.pdf  2026-11-24T10:15:00Z  1.0  s3://o/a" in result.output
    assert "failed files/b.pdf  2026-11-24T10:15:00Z  1.0  no text found" in result.output
    assert "files/z.pdf" not in result.output


def test_pipeline_ledger_list_can_show_only_failures(pipeline_ledger):
    pipeline_ledger.record(_ledger_records())

    result = runner.invoke(
        app, ["pipeline", "ledger", "list", "-s", "gats_business_cases", "--stage", "text", "--failed"]
    )

    assert "Count:  1" in result.output
    assert "files/b.pdf" in result.output
    assert "files/a.pdf" not in result.output


def test_pipeline_ledger_list_for_an_empty_stage_says_so(pipeline_ledger):
    result = runner.invoke(app, ["pipeline", "ledger", "list", "--source", "gats_business_cases", "--stage", "load"])

    assert result.exit_code == 0
    assert "Count:  0" in result.output


def test_pipeline_ledger_list_rejects_an_unknown_stage(pipeline_ledger):
    result = runner.invoke(app, ["pipeline", "ledger", "list", "--source", "gats_business_cases", "--stage", "nope"])

    assert result.exit_code == 2
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "nope" in plain
    assert "propositions" in plain


@pytest.mark.parametrize("command", [["list", "--stage", "text"], ["status"]])
def test_pipeline_ledger_commands_reject_a_source_that_is_not_a_graph_source(pipeline_ledger, command):
    result = runner.invoke(app, ["pipeline", "ledger", command[0], "--source", "nope", *command[1:]])

    assert result.exit_code == 2
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "nope" in plain
    assert "gats_business_cases" in plain
    assert "dbr_reports" not in plain


def test_pipeline_ledger_status_counts_done_and_failed_per_stage(pipeline_ledger):
    pipeline_ledger.record(_ledger_records())

    result = runner.invoke(app, ["pipeline", "ledger", "status", "--source", "gats_business_cases"])

    assert result.exit_code == 0
    lines = {line.split()[0]: line.split()[1:] for line in result.output.splitlines() if line.startswith("  ")}
    assert lines["text"] == ["1", "1"]
    assert lines["chunk"] == ["1", "0"]
    assert lines["load"] == ["0", "0"]


# ---------------------------------------------------------------------------
# dia pipeline preflight
# ---------------------------------------------------------------------------


def test_preflight_prints_one_line_per_check_and_succeeds():
    from dia.preflight import CheckResult, Status

    results = [
        CheckResult("identity", Status.OK, "dev (account 1)"),
        CheckResult("runtime config", Status.SKIP, "needs a known environment"),
    ]

    with patch("dia.preflight.run_preflight", return_value=results):
        result = runner.invoke(app, ["pipeline", "preflight"])

    assert result.exit_code == 0
    assert "[ok  ] identity: dev (account 1)" in result.output
    assert "[skip] runtime config: needs a known environment" in result.output
    assert "All 2 checks passed or were skipped." in result.output


def test_preflight_exits_with_an_error_when_a_check_fails():
    from dia.preflight import CheckResult, Status

    results = [
        CheckResult("identity", Status.OK, "dev (account 1)"),
        CheckResult("buckets", Status.FAIL, "gds-idea-dia-batch-dev: denied"),
    ]

    with patch("dia.preflight.run_preflight", return_value=results):
        result = runner.invoke(app, ["pipeline", "preflight"])

    assert result.exit_code == 1
    assert "[FAIL] buckets: gds-idea-dia-batch-dev: denied" in result.output
    assert "1 of 2 checks failed." in result.output


# ---------------------------------------------------------------------------
# dia pipeline preflight --remote, and dia pipeline tasks
# ---------------------------------------------------------------------------


def _runtime_config():
    from dia.runtime_config import RuntimeConfig

    return RuntimeConfig(
        neptune_endpoint="dia-neptune-dev.cluster-abc.eu-west-2.neptune.amazonaws.com",
        opensearch_endpoint="abc123.eu-west-2.aoss.amazonaws.com",
        cluster_name="shared-cluster",
        task_definition_arn="arn:aws:ecs:eu-west-2:992382722318:task-definition/dia-pipeline-task-dev:3",
        subnet_ids=["subnet-1"],
        security_group_id="sg-123",
        log_group="/dia-task-dev",
    )


def _remote_patches(**overrides):
    """Patch everything `dia.remote` and the config loading reach out to AWS for."""
    targets = {
        "dia.cli._load_runtime_config": _runtime_config(),
        "dia.remote.caller_started_by": "dia-cli/me",
        "dia.remote.launch": "abc123",
        "dia.remote.follow": 0,
    }
    targets.update(overrides)
    return [patch(name, return_value=value) for name, value in targets.items()]


def _invoke_with(patches, args):
    from contextlib import ExitStack

    with ExitStack() as stack:
        mocks = [stack.enter_context(p) for p in patches]
        result = runner.invoke(app, args)
    return result, mocks


def test_preflight_remote_launches_follows_and_succeeds():
    result, (_, _, launch, follow) = _invoke_with(_remote_patches(), ["pipeline", "preflight", "--remote"])

    assert result.exit_code == 0
    assert "Started task abc123" in result.output
    assert launch.call_args.args[1] == ["pipeline", "preflight"]
    assert launch.call_args.args[2] == "dia-cli/me"
    follow.assert_called_once()


def test_preflight_remote_exits_with_the_tasks_exit_code():
    result, _ = _invoke_with(_remote_patches(**{"dia.remote.follow": 1}), ["pipeline", "preflight", "--remote"])

    assert result.exit_code == 1


def test_preflight_remote_never_asks_for_confirmation():
    result, _ = _invoke_with(_remote_patches(), ["pipeline", "preflight", "--remote"])

    assert "[y/N]" not in result.output
    assert result.exit_code == 0


def test_preflight_remote_no_wait_returns_after_launching():
    result, (_, _, launch, follow) = _invoke_with(_remote_patches(), ["pipeline", "preflight", "--remote", "--no-wait"])

    assert result.exit_code == 0
    launch.assert_called_once()
    follow.assert_not_called()
    assert "dia pipeline tasks logs abc123 --follow" in result.output


def test_preflight_remote_reports_a_launch_failure():
    from dia.remote import RemoteError

    patches = _remote_patches()
    patches[2] = patch("dia.remote.launch", side_effect=RemoteError("ECS did not start the task: MISSING"))
    result, _ = _invoke_with(patches, ["pipeline", "preflight", "--remote"])

    assert result.exit_code == 1
    assert "ECS did not start the task" in result.output


def test_preflight_remote_ctrl_c_leaves_the_task_running_and_says_how_to_follow_it():
    patches = _remote_patches()
    patches[3] = patch("dia.remote.follow", side_effect=KeyboardInterrupt)
    result, _ = _invoke_with(patches, ["pipeline", "preflight", "--remote"])

    assert result.exit_code == 130
    assert "still running" in result.output
    assert "dia pipeline tasks logs abc123 --follow" in result.output


def test_preflight_without_remote_does_not_touch_ecs():
    from dia.preflight import CheckResult, Status

    results = [CheckResult("identity", Status.OK, "dev")]
    with (
        patch("dia.preflight.run_preflight", return_value=results),
        patch("dia.remote.launch") as launch,
    ):
        result = runner.invoke(app, ["pipeline", "preflight"])

    assert result.exit_code == 0
    launch.assert_not_called()


def _info(task_id="abc123", status="STOPPED", exit_code=0):
    from datetime import UTC, datetime

    from dia.remote import TaskInfo

    return TaskInfo(
        task_id=task_id,
        status=status,
        command="pipeline preflight",
        started_by="dia-cli/me",
        created_at=datetime(2026, 10, 16, 9, 0, tzinfo=UTC),
        exit_code=exit_code,
        stop_reason=None,
    )


def test_tasks_lists_tasks_with_status_exit_code_and_who_started_them():
    patches = [
        patch("dia.cli._load_runtime_config", return_value=_runtime_config()),
        patch("dia.remote.list_tasks", return_value=[_info()]),
    ]
    result, (_, list_tasks) = _invoke_with(patches, ["pipeline", "tasks"])

    assert result.exit_code == 0
    assert "abc123" in result.output
    assert "STOPPED" in result.output
    assert "dia-cli/me" in result.output
    assert "pipeline preflight" in result.output
    assert "about an hour" in result.output
    assert list_tasks.call_args.kwargs["started_by"] is None


def test_tasks_mine_filters_to_the_callers_label():
    patches = [
        patch("dia.cli._load_runtime_config", return_value=_runtime_config()),
        patch("dia.remote.caller_started_by", return_value="dia-cli/me"),
        patch("dia.remote.list_tasks", return_value=[]),
    ]
    result, (_, _, list_tasks) = _invoke_with(patches, ["pipeline", "tasks", "--mine"])

    assert result.exit_code == 0
    assert "No tasks found." in result.output
    assert list_tasks.call_args.kwargs["started_by"] == "dia-cli/me"


def test_tasks_logs_prints_the_lines():
    from dia.remote import LogPage

    patches = [
        patch("dia.cli._load_runtime_config", return_value=_runtime_config()),
        patch("dia.remote.read_log_page", return_value=LogPage(["line one", "line two"], "t")),
    ]
    result, _ = _invoke_with(patches, ["pipeline", "tasks", "logs", "abc123"])

    assert result.exit_code == 0
    assert "line one" in result.output
    assert "line two" in result.output


def test_tasks_logs_follow_exits_with_the_tasks_exit_code():
    patches = [
        patch("dia.cli._load_runtime_config", return_value=_runtime_config()),
        patch("dia.remote.follow", return_value=2),
    ]
    result, _ = _invoke_with(patches, ["pipeline", "tasks", "logs", "abc123", "--follow"])

    assert result.exit_code == 2


def test_tasks_stop_stops_the_task():
    patches = [
        patch("dia.cli._load_runtime_config", return_value=_runtime_config()),
        patch("dia.remote.stop"),
    ]
    result, (_, stop) = _invoke_with(patches, ["pipeline", "tasks", "stop", "abc123"])

    assert result.exit_code == 0
    assert stop.call_args.args[1] == "abc123"
    assert "abc123" in result.output


def test_tasks_stop_reports_a_failure():
    from dia.remote import RemoteError

    patches = [
        patch("dia.cli._load_runtime_config", return_value=_runtime_config()),
        patch("dia.remote.stop", side_effect=RemoteError("Could not stop task abc123: nope")),
    ]
    result, _ = _invoke_with(patches, ["pipeline", "tasks", "stop", "abc123"])

    assert result.exit_code == 1
    assert "Could not stop" in result.output


def test_tasks_exits_with_a_clear_message_when_the_runtime_config_cannot_be_read():
    from dia.runtime_config import RuntimeConfigError

    with (
        patch("dia.cli_helpers.current_names", return_value=DEV_NAMES),
        patch("dia.runtime_config.RuntimeConfig.load", side_effect=RuntimeConfigError("parameter missing")),
    ):
        result = runner.invoke(app, ["pipeline", "tasks"])

    assert result.exit_code == 1
    assert "parameter missing" in result.output


def test_no_wait_without_remote_is_a_usage_error():
    with patch("dia.preflight.run_preflight") as run:
        result = runner.invoke(app, ["pipeline", "preflight", "--no-wait"])

    # In GitHub Actions typer colours its errors, which splits the text with ANSI codes.
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert result.exit_code == 2
    assert "--no-wait only applies with --remote" in plain
    run.assert_not_called()
