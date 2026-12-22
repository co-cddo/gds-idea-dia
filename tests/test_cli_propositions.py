"""Tests for `dia pipeline propositions`: the options, and a local run against fake chunk outputs."""

import json
import re
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from gds_idea_cdk_constructs import DeploymentEnvironment
from graphrag_toolkit.lexical_graph.errors import ModelError
from typer.testing import CliRunner

from dia.cli import app
from dia.extraction.errors import DocumentExtractionError
from dia.extraction.propositions import PROPOSITIONS_METADATA_KEY
from dia.naming import Bucket
from dia.pipeline.models import ChunkOutput
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status

runner = CliRunner()

SOURCE = "gats_business_cases"
DEV = DeploymentEnvironment.DEVELOPMENT
ECS_MARKER = "ECS_CONTAINER_METADATA_URI_V4"
VERSION = "2026-11-24T10:15:00Z"


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _run(*args, **kwargs):
    return runner.invoke(app, ["pipeline", "propositions", *args], **kwargs)


def _chunk_output(key: str, department: str = "HMRC") -> dict:
    return asdict(
        ChunkOutput(
            key=key,
            source_name=SOURCE,
            version=VERSION,
            fingerprint="chunk-fp",
            code_version="chunk-1",
            chunked_at="2026-12-16T10:00:00+00:00",
            chunks=[
                {
                    "id_": f"{key}#{i}",
                    "text": f"Chunk {i}.",
                    "metadata": {"department_name": department},
                    "relationships": {},
                    "class_name": "TextNode",
                }
                for i in range(2)
            ],
        )
    )


class FakeProposer:
    """Stands in for `Proposer`: two propositions per chunk, or the error set on the class."""

    fingerprint = "fp-test"
    calls = 0
    error: Exception | None = None

    def __init__(self, llm, config):
        pass

    @staticmethod
    def render(node):
        return f"PROMPT {node.text}"

    @staticmethod
    def parse(answer):
        return [line for line in answer.split("\n") if line]

    def __call__(self, nodes):
        FakeProposer.calls += len(nodes)
        if FakeProposer.error:
            raise FakeProposer.error
        return [["Title", f"{n.text} proposed"] for n in nodes]


@pytest.fixture(autouse=True)
def _fakes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ECS_MARKER, raising=False)
    FakeProposer.calls, FakeProposer.error = 0, None
    with (
        patch("dia.extraction.propositions.Proposer", FakeProposer),
        patch("dia.extraction.llm.build_llm", return_value=object()),
        patch("dia.cli_helpers.detect_environment", return_value=DEV),
    ):
        yield


@pytest.fixture
def prop_ledger(tmp_path):
    """Stands in for `open_ledger`, which would read the real table."""
    local = LocalLedger(tmp_path / "prop-ledger")
    with patch("dia.pipeline_ledger.open_ledger", return_value=local) as opened:
        local.opened = opened
        yield local


@pytest.fixture
def local_chunks():
    """What a local `dia pipeline chunk` run leaves: output files and a ledger."""
    ledger = LocalLedger(Path("output/ledger"))
    for key in ("files/a.pdf", "files/b.pdf"):
        path = Path("output/chunks") / SOURCE / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_chunk_output(key)))
        ledger.record(
            [LedgerRecord.done(SOURCE, Stage.CHUNK, key, VERSION, code_version="c", output_location=str(path))]
        )


def test_a_local_run_writes_only_under_output_and_records_the_document(local_chunks, prop_ledger):
    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 0, result.output
    written = list(Path("output/propositions").rglob("*.json"))
    assert len(written) == 1
    payload = json.loads(written[0].read_text())
    assert payload["fingerprint"] == "fp-test"
    assert payload["chunks"][0]["metadata"][PROPOSITIONS_METADATA_KEY] == ["Title", "Chunk 0. proposed"]
    assert [(r.status, r.version) for r in prop_ledger.records(SOURCE, Stage.PROPOSITIONS)] == [(Status.DONE, VERSION)]
    out = _plain(result.output)
    assert re.search(r"attempted:\s+1", out)
    assert re.search(r"propositions written:\s+4", out)
    assert "Chunks:    output/chunks/gats_business_cases/" in out


def test_the_ledger_is_opened_for_a_local_run_of_this_stage(local_chunks, prop_ledger):
    _run("--limit", "1", "--input", "local", "--ignore-ledger")

    kwargs = prop_ledger.opened.call_args.kwargs
    assert prop_ledger.opened.call_args.args[:2] == (SOURCE, Stage.PROPOSITIONS)
    assert (kwargs["remote"], kwargs["ignore_ledger"]) == (False, True)


def test_a_second_run_does_nothing(local_chunks, prop_ledger):
    _run("--limit", "2", "--input", "local")
    FakeProposer.calls = 0

    result = _run("--limit", "2", "--input", "local")

    assert FakeProposer.calls == 0
    assert re.search(r"already done:\s+2", _plain(result.output))


def test_a_document_the_model_rejects_is_listed_as_failed(local_chunks, prop_ledger):
    FakeProposer.error = DocumentExtractionError("a chunk is over the limit")

    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 0
    assert "a chunk is over the limit" in result.output
    assert [r.status for r in prop_ledger.records(SOURCE, Stage.PROPOSITIONS)] == [Status.FAILED]


def test_a_model_error_stops_the_run_with_exit_code_1(local_chunks, prop_ledger):
    FakeProposer.error = ModelError("throttled")

    result = _run("--limit", "2", "--input", "local")

    assert result.exit_code == 1
    assert "The run stopped" in result.output
    assert prop_ledger.records(SOURCE, Stage.PROPOSITIONS) == []


def test_departments_are_passed_to_the_stage(local_chunks, prop_ledger):
    result = _run("--limit", "2", "--input", "local", "--departments", "Home Office")

    assert re.search(r"other departments:\s+2", _plain(result.output))
    assert FakeProposer.calls == 0


def test_the_default_input_is_the_real_chunk_ledger(prop_ledger):
    with patch("dia.pipeline_ledger.DynamoLedger.from_names") as real:
        real.return_value.records.return_value = []
        result = _run("--limit", "1")

    assert result.exit_code == 0, result.output
    assert "Chunks:    s3://gds-idea-dia-chunks-dev/gats_business_cases/" in result.output
    real.return_value.records.assert_called_once_with(SOURCE, Stage.CHUNK)


class TestEstimate:
    def test_it_needs_no_limit_and_does_not_call_the_model_or_write(self, local_chunks, prop_ledger):
        with patch("dia.extraction.llm.build_llm") as build:
            result = _run("--estimate", "--input", "local")

        assert result.exit_code == 0, result.output
        out = _plain(result.output)
        assert re.search(r"documents:\s+2", out)
        assert re.search(r"chunks \(one model call each\):\s+4", out)
        assert "cost (about)" in out
        build.assert_not_called()
        assert FakeProposer.calls == 0
        assert not Path("output/propositions").exists()
        assert prop_ledger.records(SOURCE, Stage.PROPOSITIONS) == []

    def test_it_follows_the_limit(self, local_chunks, prop_ledger):
        result = _run("--estimate", "--input", "local", "--limit", "1")

        assert re.search(r"documents:\s+1", _plain(result.output))


class TestOptions:
    def test_a_limit_is_required_unless_estimating(self):
        result = _run()

        assert result.exit_code == 2
        assert "--limit" in _plain(result.output)

    @pytest.mark.parametrize("flag", ["--yes", "--no-wait"])
    def test_yes_and_no_wait_need_remote(self, flag):
        result = _run("--limit", "1", flag)

        assert result.exit_code == 2
        assert "only applies with --remote" in _plain(result.output)

    @pytest.mark.parametrize("args", [["--ignore-ledger"], ["--input", "local"], ["--estimate"]])
    def test_local_only_options_are_refused_with_remote(self, args):
        result = _run("--remote", "--limit", "1", *args)

        assert result.exit_code == 2

    def test_remote_cannot_be_used_inside_a_task(self, monkeypatch):
        monkeypatch.setenv(ECS_MARKER, "http://169.254.170.2/v4/x")

        assert _run("--remote", "--limit", "1").exit_code == 2

    @pytest.mark.parametrize("args", [["--ignore-ledger"], ["--input", "local"], ["--estimate"]])
    def test_local_only_options_are_refused_inside_a_task(self, monkeypatch, args):
        monkeypatch.setenv(ECS_MARKER, "http://169.254.170.2/v4/x")

        assert _run(*args).exit_code == 2

    def test_a_bad_model_is_refused_before_a_task_is_started(self):
        with patch("dia.cli._run_remote") as launch:
            result = _run("--remote", "--limit", "1", "--model", "nope")

        assert result.exit_code == 2
        launch.assert_not_called()

    def test_a_departments_value_with_no_name_is_refused(self):
        assert _run("--limit", "1", "--departments", ",").exit_code == 2


class TestModel:
    def test_the_default_model_is_used_when_none_is_given(self, local_chunks, prop_ledger):
        result = _run("--limit", "1", "--input", "local")

        assert "Model:" in result.output and "eu.anthropic.claude-sonnet-4-6" in result.output

    def test_an_approved_model_can_be_chosen(self, local_chunks, prop_ledger):
        result = _run("--limit", "1", "--input", "local", "--model", "eu.anthropic.claude-opus-5")

        assert result.exit_code == 0, result.output
        assert "eu.anthropic.claude-opus-5" in result.output

    def test_the_estimate_is_priced_for_the_chosen_model(self, local_chunks, prop_ledger):
        sonnet = _run("--estimate", "--input", "local").output
        opus = _run("--estimate", "--input", "local", "--model", "eu.anthropic.claude-opus-5").output

        cost = lambda out: float(re.search(r"cost \(about\):\s+£([\d.,]+)", _plain(out)).group(1).replace(",", ""))  # noqa: E731
        assert cost(opus) > cost(sonnet)

    def test_a_model_that_is_not_approved_is_refused(self):
        result = _run("--limit", "1", "--model", "eu.anthropic.claude-haiku-4-5")

        assert result.exit_code == 2
        assert "not approved" in _plain(result.output)


# --- --remote and the confirmations ---

PROD = DeploymentEnvironment.PRODUCTION


def _remote(*args, environment, answer=None):
    with patch("dia.cli_helpers.detect_environment", return_value=environment), patch("dia.cli._run_remote") as launch:
        result = _run("--remote", *args, input=answer)
    return result, launch


class TestRemote:
    def test_in_dev_with_a_limit_it_starts_the_task_without_asking(self):
        result, launch = _remote("--limit", "10", environment=DEV)

        assert result.exit_code == 0, result.output
        assert "[y/N]" not in result.output
        launch.assert_called_once_with(["pipeline", "propositions", "--limit", "10"], wait=True)

    def test_in_dev_without_a_limit_it_warns_and_defaults_to_no(self):
        result, launch = _remote(environment=DEV, answer="\n")

        assert result.exit_code != 0 and "No --limit" in result.output
        launch.assert_not_called()

    def test_in_dev_without_a_limit_it_starts_if_the_answer_is_yes(self):
        result, launch = _remote(environment=DEV, answer="y\n")

        assert result.exit_code == 0, result.output
        launch.assert_called_once_with(["pipeline", "propositions"], wait=True)

    def test_in_prod_it_always_asks(self):
        result, launch = _remote("--limit", "3", environment=PROD, answer="n\n")

        assert "PRODUCTION" in result.output
        launch.assert_not_called()

    def test_the_task_gets_the_options_including_the_model_but_never_remote_or_yes(self):
        result, launch = _remote(
            "--limit", "4", "--departments", "A,B", "--model", "eu.anthropic.claude-opus-5",
            "--retry-failed", "--yes", "--no-wait", environment=PROD,
        )  # fmt: skip

        assert result.exit_code == 0, result.output
        launch.assert_called_once_with(
            [
                "pipeline", "propositions", "--limit", "4", "--departments", "A,B",
                "--model", "eu.anthropic.claude-opus-5", "--retry-failed",
            ],
            wait=False,
        )  # fmt: skip


# --- inside a task ---


class FakeBatchService:
    """Stands in for `BedrockBatch`: remembers its settings and the jobs, and finishes a job when told to."""

    instances: list = []
    submitted: list = []
    finished: dict = {}

    def __init__(self, bedrock, s3, config, settings):
        self.settings = settings
        self.config = config
        FakeBatchService.instances.append(self)

    def submit(self, records):
        from dia.extraction.batch import JobRef, Submission

        FakeBatchService.submitted.append(list(records))
        n = len(FakeBatchService.submitted)
        return Submission(JobRef(f"arn:job/{n}", f"manifest/{n}.json"), len(records), 100 - len(records))

    def status(self, job):
        from dia.extraction.batch import JobState, JobStatus

        if job.job_arn in FakeBatchService.finished:
            return JobStatus(JobState.FINISHED, None, "Completed")
        return JobStatus(JobState.RUNNING, None, "InProgress")

    def collect(self, job):
        return FakeBatchService.finished[job.job_arn]

    def job_size(self, job):
        return 4, 96


def _runtime_config():
    from dia.runtime_config import RuntimeConfig

    return RuntimeConfig(
        neptune_endpoint="neptune.example",
        opensearch_endpoint="search.example",
        cluster_name="cluster",
        task_definition_arn="arn:task",
        subnet_ids=["subnet-1"],
        security_group_id="sg-1",
        log_group="/dia-task-dev",
        batch_role_arn="arn:aws:iam::111122223333:role/dia-batch-inference-dev",
    )


@pytest.fixture
def in_task(monkeypatch, tmp_path):
    """A task in dev: the chunks and graph-raw buckets are moto, the ledger is a local file, Bedrock is scripted."""
    import boto3
    from moto import mock_aws

    from dia.naming import Bucket, Names

    monkeypatch.setenv(ECS_MARKER, "http://169.254.170.2/v4/x")
    FakeBatchService.instances, FakeBatchService.submitted, FakeBatchService.finished = [], [], {}
    names = Names(DEV)
    ledger = LocalLedger(tmp_path / "real-ledger")
    with (
        mock_aws(),
        patch("dia.pipeline_ledger.DynamoLedger.from_names", return_value=ledger),
        patch("dia.runtime_config.RuntimeConfig.load", return_value=_runtime_config()),
        patch("dia.extraction.batch.BedrockBatch", FakeBatchService),
    ):
        s3 = boto3.client("s3", region_name="eu-west-2")
        for bucket in (Bucket.CHUNKS, Bucket.GRAPH_RAW):
            s3.create_bucket(Bucket=names(bucket), CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        chunks = names(Bucket.CHUNKS)
        s3.put_object(Bucket=chunks, Key=f"{SOURCE}/files/a.pdf.json", Body=json.dumps(_chunk_output("files/a.pdf")))
        ledger.record(
            [
                LedgerRecord.done(
                    SOURCE,
                    Stage.CHUNK,
                    "files/a.pdf",
                    VERSION,
                    code_version="c",
                    output_location=f"s3://{chunks}/{SOURCE}/files/a.pdf.json",
                )
            ]
        )
        yield SimpleNamespace(s3=s3, ledger=ledger, graph_raw=names(Bucket.GRAPH_RAW), names=names)


def _graph_raw_keys(in_task):
    listing = in_task.s3.list_objects_v2(Bucket=in_task.graph_raw)
    return [o["Key"] for o in listing.get("Contents", [])]


class TestInATask:
    def test_the_first_run_submits_a_job_and_writes_nothing(self, in_task):
        result = _run()

        assert result.exit_code == 0, result.output
        (requests,) = FakeBatchService.submitted
        assert [r.record_id for r in requests] == ["files/a.pdf#0", "files/a.pdf#1"]
        assert [r.prompt for r in requests] == ["PROMPT Chunk 0.", "PROMPT Chunk 1."]
        (record,) = in_task.ledger.records(SOURCE, Stage.PROPOSITIONS)
        assert (record.status, record.job_arn) == (Status.SUBMITTED, "arn:job/1")
        assert _graph_raw_keys(in_task) == []
        out = _plain(result.output)
        assert re.search(r"documents put in:\s+1", out) and re.search(r"padding added:\s+98", out)
        assert "Run this command again later" in out

    def test_the_batch_settings_come_from_the_runtime_config_and_names(self, in_task):
        _run()

        (batch,) = FakeBatchService.instances
        assert batch.settings.role_arn == "arn:aws:iam::111122223333:role/dia-batch-inference-dev"
        assert batch.settings.bucket == in_task.names(Bucket.BATCH)
        assert batch.settings.key_prefix == f"propositions/{SOURCE}"
        assert batch.settings.timeout_hours == 168
        assert batch.config.extraction_model == "eu.anthropic.claude-sonnet-4-6"

    def test_a_second_run_with_the_job_still_running_does_nothing(self, in_task):
        _run()

        result = _run()

        assert len(FakeBatchService.submitted) == 1
        assert re.search(r"still running:\s+1", _plain(result.output))

    def test_a_run_after_the_job_finished_writes_the_output_to_graph_raw_and_records_it_done(self, in_task):
        _run()
        FakeBatchService.finished["arn:job/1"] = {"files/a.pdf#0": "Title\nFact A.", "files/a.pdf#1": "Title\nFact B."}

        result = _run()

        assert result.exit_code == 0, result.output
        assert _graph_raw_keys(in_task) == [f"propositions/{SOURCE}/files/a.pdf.json"]
        body = in_task.s3.get_object(Bucket=in_task.graph_raw, Key=f"propositions/{SOURCE}/files/a.pdf.json")["Body"]
        chunks = json.loads(body.read())["chunks"]
        assert [c["metadata"][PROPOSITIONS_METADATA_KEY] for c in chunks] == [
            ["Title", "Fact A."],
            ["Title", "Fact B."],
        ]
        (record,) = in_task.ledger.records(SOURCE, Stage.PROPOSITIONS)
        assert record.status is Status.DONE
        assert record.output_location == f"s3://{in_task.graph_raw}/propositions/{SOURCE}/files/a.pdf.json"
        assert not Path("output/propositions").exists()

    def test_the_options_are_used(self, in_task):
        result = _run("--departments", "Home Office", "--limit", "1")

        assert re.search(r"other departments:\s+1", _plain(result.output))
        assert FakeBatchService.submitted == []

    def test_a_chosen_model_reaches_the_batch(self, in_task):
        _run("--model", "eu.anthropic.claude-opus-5")

        assert FakeBatchService.instances[0].config.extraction_model == "eu.anthropic.claude-opus-5"

    def test_an_error_from_aws_stops_the_run_with_exit_code_1(self, in_task):
        from botocore.exceptions import ClientError

        def refuse(self, records):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "CreateModelInvocationJob")

        with patch.object(FakeBatchService, "submit", refuse):
            result = _run()

        assert result.exit_code == 1 and "The run stopped" in result.output
        assert in_task.ledger.records(SOURCE, Stage.PROPOSITIONS) == []


# --- dia pipeline batch jobs ---


def _jobs(*args):
    return runner.invoke(app, ["pipeline", "batch", "jobs", *args])


class TestBatchJobs:
    @pytest.fixture
    def ledger(self, tmp_path):
        ledger = LocalLedger(tmp_path / "ledger")
        with (
            patch("dia.pipeline_ledger.DynamoLedger.from_names", return_value=ledger),
            patch("dia.extraction.batch.BedrockBatch", FakeBatchService),
        ):
            FakeBatchService.finished = {}
            yield ledger

    def _submit(self, ledger, *keys, stage=Stage.PROPOSITIONS, job="arn:job/9"):
        ledger.record(
            [
                LedgerRecord.submitted(
                    SOURCE, stage, key, VERSION, code_version="1", job_arn=job, manifest_key="m/9.json"
                )
                for key in keys
            ]
        )

    def test_it_lists_each_job_once_with_its_documents_status_and_size(self, ledger):
        self._submit(ledger, "files/a.pdf", "files/b.pdf")

        result = _jobs()

        out = _plain(result.output)
        assert result.exit_code == 0, out
        assert "propositions  InProgress" in out
        assert "2 documents, 4 requests, 96 padding" in out
        assert out.count("arn:job/9") == 1

    def test_a_finished_job_says_so(self, ledger):
        self._submit(ledger, "files/a.pdf")
        FakeBatchService.finished["arn:job/9"] = {}

        assert "Completed" in _jobs().output

    def test_a_stage_can_be_chosen(self, ledger):
        self._submit(ledger, "files/a.pdf", stage=Stage.TOPICS)

        assert "No documents are submitted" in _jobs("--stage", "propositions").output
        assert "topics  InProgress" in _jobs("--stage", "topics").output

    def test_a_stage_with_no_batch_jobs_is_refused(self, ledger):
        assert _jobs("--stage", "text").exit_code == 2

    def test_with_nothing_submitted_it_says_so(self, ledger):
        assert "No documents are submitted" in _jobs().output

    def test_documents_that_are_done_or_failed_are_not_listed(self, ledger):
        ledger.record([LedgerRecord.done(SOURCE, Stage.PROPOSITIONS, "files/a.pdf", VERSION, code_version="1")])

        assert "No documents are submitted" in _jobs().output

    def test_a_job_bedrock_cannot_describe_is_listed_as_unknown(self, ledger):
        from botocore.exceptions import ClientError

        self._submit(ledger, "files/a.pdf")

        def refuse(self, job):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetModelInvocationJob")

        with patch.object(FakeBatchService, "status", refuse):
            out = _jobs().output

        assert "propositions  unknown" in out and "arn:job/9" in out
