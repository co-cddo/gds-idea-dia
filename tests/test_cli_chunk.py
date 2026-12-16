"""Tests for `dia pipeline chunk`: the options, and a local run against fake text outputs."""

import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import boto3
import pytest
from botocore.exceptions import ClientError
from gds_idea_cdk_constructs import DeploymentEnvironment
from moto import mock_aws
from typer.testing import CliRunner

from dia.chunking.embedder import EmbeddingFailure
from dia.cli import app
from dia.naming import Bucket, Names
from dia.pipeline.models import TextExtractionOutput
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status

runner = CliRunner()

SOURCE = "gats_business_cases"
DEV = DeploymentEnvironment.DEVELOPMENT
PROD = DeploymentEnvironment.PRODUCTION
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
    reject: str | None = None

    def __init__(self, client, *, model_id):
        self.model_id = model_id

    def __call__(self, texts):
        if FakeTitan.error:
            raise FakeTitan.error
        FakeTitan.texts += len(texts)
        return [
            EmbeddingFailure(FakeTitan.reject)
            if FakeTitan.reject
            else [b / 255 for b in hashlib.sha256(t.encode()).digest()[:8]]
            for t in texts
        ]


@pytest.fixture(autouse=True)
def _fake_embedder(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ECS_MARKER, raising=False)
    FakeTitan.texts, FakeTitan.error, FakeTitan.reject = 0, None, None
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
        ["--limit", "1", "--yes"],
        ["--limit", "1", "--no-wait"],
        ["--limit", "1", "--remote", "--ignore-ledger"],
        ["--limit", "1", "--remote", "--input", "local"],
    ],
)
def test_bad_options_are_usage_errors_and_nothing_is_opened(args, chunk_ledger):
    result = _run(*args)

    assert result.exit_code == 2
    chunk_ledger.opened.assert_not_called()


def test_remote_cannot_be_used_inside_a_task(monkeypatch, chunk_ledger):
    monkeypatch.setenv(ECS_MARKER, "http://169.254.170.2/v4/x")

    assert _run("--remote", "--limit", "1").exit_code == 2
    chunk_ledger.opened.assert_not_called()


# --- --remote and the confirmations ---


def _remote(*args, environment, answer=None):
    with patch("dia.cli_helpers.detect_environment", return_value=environment), patch("dia.cli._run_remote") as launch:
        result = _run("--remote", *args, input=answer)
    return result, launch


def test_remote_in_dev_with_a_limit_starts_the_task_without_asking():
    result, launch = _remote("--limit", "10", environment=DEV)

    assert result.exit_code == 0, result.output
    assert "[y/N]" not in result.output
    launch.assert_called_once_with(["pipeline", "chunk", "--limit", "10"], wait=True)


def test_remote_in_dev_without_a_limit_warns_and_defaults_to_no():
    result, launch = _remote(environment=DEV, answer="\n")

    assert result.exit_code != 0
    assert "No --limit" in result.output
    launch.assert_not_called()


def test_remote_in_dev_without_a_limit_starts_if_the_answer_is_yes():
    result, launch = _remote(environment=DEV, answer="y\n")

    assert result.exit_code == 0, result.output
    launch.assert_called_once_with(["pipeline", "chunk"], wait=True)


def test_remote_in_prod_always_asks_even_with_a_limit():
    result, launch = _remote("--limit", "3", environment=PROD, answer="n\n")

    assert "PRODUCTION" in result.output
    launch.assert_not_called()


def test_the_task_gets_the_options_but_never_remote_or_yes():
    result, launch = _remote("--limit", "4", "--retry-failed", "--yes", "--no-wait", environment=PROD)

    assert result.exit_code == 0, result.output
    launch.assert_called_once_with(["pipeline", "chunk", "--limit", "4", "--retry-failed"], wait=False)


# --- inside a task ---


class FakeBatchEmbedder:
    """Stands in for `BatchEmbedder`: hash vectors, and a count of jobs and padding like the real one."""

    made: list["FakeBatchEmbedder"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.jobs = self.padding = 0
        FakeBatchEmbedder.made.append(self)

    def __call__(self, texts):
        self.jobs += 1
        self.padding += max(0, 100 - len(texts))
        return [[b / 255 for b in hashlib.sha256(t.encode()).digest()[:8]] for t in texts]


@pytest.fixture
def in_task(monkeypatch, tmp_path):
    """A task in dev: the real text bucket and ledger are fakes, and the chunks bucket is empty."""
    monkeypatch.setenv(ECS_MARKER, "http://169.254.170.2/v4/x")
    FakeBatchEmbedder.made = []
    names = Names(DEV)
    text_bucket, chunks_bucket = names(Bucket.TEXT_EXTRACTED), names(Bucket.CHUNKS)
    text_ledger = LocalLedger(tmp_path / "real-text-ledger")
    config = SimpleNamespace(batch_role_arn="arn:aws:iam::000000000000:role/batch")
    with (
        mock_aws(),
        patch("dia.chunking.embedder.BatchEmbedder", FakeBatchEmbedder),
        patch("dia.pipeline_ledger.DynamoLedger.from_names", return_value=text_ledger),
        patch("dia.runtime_config.RuntimeConfig.load", return_value=config),
    ):
        s3 = boto3.client("s3", region_name="eu-west-2")
        for bucket in (text_bucket, chunks_bucket):
            s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        key = "files/a.pdf"
        s3.put_object(Bucket=text_bucket, Key=f"{SOURCE}/{key}.json", Body=json.dumps(_text_output(key)))
        text_ledger.record(
            [
                LedgerRecord.done(
                    SOURCE,
                    Stage.TEXT,
                    key,
                    VERSION,
                    code_version="t",
                    output_location=f"s3://{text_bucket}/{SOURCE}/{key}.json",
                )
            ]
        )
        yield SimpleNamespace(s3=s3, chunks_bucket=chunks_bucket)


def test_inside_a_task_it_uses_batch_jobs_the_real_ledger_and_the_chunks_bucket(in_task, chunk_ledger):
    result = _run()

    assert result.exit_code == 0, result.output
    assert chunk_ledger.opened.call_args.kwargs["remote"] is True
    body = in_task.s3.get_object(Bucket=in_task.chunks_bucket, Key=f"{SOURCE}/files/a.pdf.json")["Body"].read()
    assert json.loads(body)["key"] == "files/a.pdf"
    assert not Path("output/chunks").exists()
    (record,) = chunk_ledger.records(SOURCE, Stage.CHUNK)
    assert record.output_location == f"s3://{in_task.chunks_bucket}/{SOURCE}/files/a.pdf.json"
    (embedder,) = FakeBatchEmbedder.made
    assert embedder.kwargs["role_arn"] == "arn:aws:iam::000000000000:role/batch"
    assert embedder.kwargs["bucket"] == Names(DEV)(Bucket.BATCH)
    assert embedder.kwargs["key_prefix"] == f"chunking/{SOURCE}"
    out = _plain(result.output)
    assert re.search(r"batch jobs:\s+1", out)
    assert re.search(r"padding records \(thrown away\):\s+88", out)


def test_inside_a_task_no_limit_is_fine_and_it_never_asks(in_task, chunk_ledger):
    result = _run()

    assert result.exit_code == 0, result.output
    assert "[y/N]" not in result.output


def test_inside_a_task_a_failed_batch_job_stops_the_run(in_task, chunk_ledger):
    from dia.embeddings import BatchEmbeddingJobError

    with patch.object(FakeBatchEmbedder, "__call__", side_effect=BatchEmbeddingJobError("job ended: Failed")):
        result = _run()

    assert result.exit_code == 1
    assert "job ended: Failed" in _plain(result.output)
    assert chunk_ledger.records(SOURCE, Stage.CHUNK) == []


def test_a_bedrock_error_stops_the_run_and_records_nothing(local_text, chunk_ledger):
    FakeTitan.error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "InvokeModel")

    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 1
    assert "The run stopped" in _plain(result.output)
    assert chunk_ledger.records(SOURCE, Stage.CHUNK) == []


def test_a_failed_document_is_listed_and_the_exit_code_is_zero(local_text, chunk_ledger):
    FakeTitan.reject = "a window is over the limit"

    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 0
    out = _plain(result.output)
    assert "Failed" in out and "a window is over the limit" in out
