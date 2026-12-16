"""Tests for `dia pipeline chunk`: the options, and a local run against fake text outputs."""

import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
from botocore.exceptions import ClientError
from gds_idea_cdk_constructs import DeploymentEnvironment
from moto import mock_aws
from typer.testing import CliRunner

from dia.cli import app
from dia.naming import Bucket, Names
from dia.pipeline.models import TextExtractionOutput
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status

runner = CliRunner()

SOURCE = "gats_business_cases"
DEV = DeploymentEnvironment.DEVELOPMENT
ECS_MARKER = "ECS_CONTAINER_METADATA_URI_V4"
VERSION = "2026-11-24T10:15:00Z"
TEXT = "".join(f"Sentence number {i} about topic {i // 3}. " for i in range(12))


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _run(*args, **kwargs):
    return runner.invoke(app, ["pipeline", "chunk", *args], **kwargs)


def _text_output(key: str) -> dict:
    return asdict(
        TextExtractionOutput(
            key=key,
            source_name=SOURCE,
            content_type="application/pdf",
            version=VERSION,
            text=TEXT,
            chars=len(TEXT),
            metadata={"department_name": "HMRC"},
            extracted_at="2026-12-04T09:00:00+00:00",
            code_version="text-1",
        )
    )


class FakeTitan:
    """Stands in for `TitanEmbedder`: one hash vector per text, and a record of how many."""

    texts = 0
    error: Exception | None = None

    def __init__(self, client, *, model_id):
        self.model_id = model_id

    def __call__(self, texts):
        if FakeTitan.error:
            raise FakeTitan.error
        FakeTitan.texts += len(texts)
        return [[b / 255 for b in hashlib.sha256(t.encode()).digest()[:8]] for t in texts]


@pytest.fixture(autouse=True)
def _fake_embedder(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ECS_MARKER, raising=False)
    FakeTitan.texts, FakeTitan.error = 0, None
    with (
        patch("dia.chunking.embedder.TitanEmbedder", FakeTitan),
        patch("dia.cli_helpers.detect_environment", return_value=DEV),
    ):
        yield


@pytest.fixture
def chunk_ledger(tmp_path):
    """Stands in for `open_ledger`, which would read the real table."""
    local = LocalLedger(tmp_path / "chunk-ledger")
    with patch("dia.pipeline_ledger.open_ledger", return_value=local) as opened:
        local.opened = opened
        yield local


@pytest.fixture
def local_text():
    """What a local `dia pipeline text` run leaves: output files and a ledger."""
    ledger = LocalLedger(Path("output/ledger"))
    for key in ("files/a.pdf", "files/b.pdf"):
        path = Path("output/text-extracted") / SOURCE / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_text_output(key)))
        ledger.record(
            [LedgerRecord.done(SOURCE, Stage.TEXT, key, VERSION, code_version="t", output_location=str(path))]
        )


def test_a_local_run_chunks_and_writes_only_under_output(local_text, chunk_ledger):
    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 0, result.output
    written = list(Path("output/chunks").rglob("*.json"))
    assert len(written) == 1
    payload = json.loads(written[0].read_text())
    assert payload["source_name"] == SOURCE
    assert payload["chunks"] and payload["chunks"][0]["id_"].startswith("aws::")
    records = chunk_ledger.records(SOURCE, Stage.CHUNK)
    assert [(r.status, r.version) for r in records] == [(Status.DONE, VERSION)]
    out = _plain(result.output)
    assert re.search(r"attempted:\s+1", out)
    assert re.search(r"sentence windows embedded:\s+12", out)
    assert "Text:      output/text-extracted/gats_business_cases/" in out


def test_the_ledger_is_opened_for_a_local_run_of_the_chunk_stage(local_text, chunk_ledger):
    _run("--limit", "1", "--input", "local", "--ignore-ledger")

    kwargs = chunk_ledger.opened.call_args.kwargs
    assert chunk_ledger.opened.call_args.args[:2] == (SOURCE, Stage.CHUNK)
    assert (kwargs["remote"], kwargs["ignore_ledger"]) == (False, True)


def test_a_second_run_does_nothing(local_text, chunk_ledger):
    _run("--limit", "2", "--input", "local")
    FakeTitan.texts = 0

    result = _run("--limit", "2", "--input", "local")

    assert result.exit_code == 0
    assert FakeTitan.texts == 0
    assert re.search(r"already chunked:\s+2", _plain(result.output))


def test_input_s3_reads_the_real_text_records_and_outputs(chunk_ledger):
    bucket = Names(DEV)(Bucket.TEXT_EXTRACTED)
    key = "files/a.pdf"
    location = f"s3://{bucket}/{SOURCE}/{key}.json"
    real_text_ledger = LocalLedger(Path("real-text-ledger"))
    real_text_ledger.record(
        [LedgerRecord.done(SOURCE, Stage.TEXT, key, VERSION, code_version="t", output_location=location)]
    )
    with mock_aws():
        s3 = boto3.client("s3", region_name="eu-west-2")
        s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        s3.put_object(Bucket=bucket, Key=f"{SOURCE}/{key}.json", Body=json.dumps(_text_output(key)))
        with patch("dia.pipeline_ledger.DynamoLedger.from_names", return_value=real_text_ledger):
            result = _run("--limit", "1")

    assert result.exit_code == 0, result.output
    assert (Path("output/chunks") / SOURCE / "files/a.pdf.json").exists()
    assert f"Text:      s3://{bucket}/{SOURCE}/" in _plain(result.output)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--limit", "0"],
        ["--limit", "1", "--input", "somewhere"],
        ["--limit", "1", "--remote"],
    ],
)
def test_bad_options_are_usage_errors_and_nothing_is_opened(args, chunk_ledger):
    result = _run(*args)

    assert result.exit_code == 2
    chunk_ledger.opened.assert_not_called()


def test_it_does_not_run_inside_a_task(monkeypatch, chunk_ledger):
    monkeypatch.setenv(ECS_MARKER, "http://169.254.170.2/v4/x")

    result = _run("--limit", "1")

    assert result.exit_code == 2
    assert "only runs on a laptop" in _plain(result.output)
    chunk_ledger.opened.assert_not_called()


def test_a_bedrock_error_stops_the_run_and_records_nothing(local_text, chunk_ledger):
    FakeTitan.error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "InvokeModel")

    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 1
    assert "The run stopped" in _plain(result.output)
    assert chunk_ledger.records(SOURCE, Stage.CHUNK) == []


def test_a_failed_document_is_listed_and_the_exit_code_is_zero(local_text, chunk_ledger):
    from dia.chunking.embedder import DocumentEmbeddingError

    FakeTitan.error = DocumentEmbeddingError("a window is over the limit")

    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 0
    out = _plain(result.output)
    assert "Failed" in out and "a window is over the limit" in out
