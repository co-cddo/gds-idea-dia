"""Tests for `dia pipeline topics`: the options, and a local run against fake propositions outputs."""

import json
import re
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from batch_fakes import FakeBatchService, runtime_config
from gds_idea_cdk_constructs import DeploymentEnvironment
from graphrag_toolkit.lexical_graph.errors import ModelError
from typer.testing import CliRunner

from dia.cli import app
from dia.extraction.errors import DocumentExtractionError
from dia.extraction.propositions import PROPOSITIONS_METADATA_KEY
from dia.extraction.topics import TOPICS_METADATA_KEY
from dia.naming import Bucket, Names
from dia.pipeline.models import PropositionsOutput
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status

runner = CliRunner()

SOURCE = "gats_business_cases"
DEV = DeploymentEnvironment.DEVELOPMENT
ECS_MARKER = "ECS_CONTAINER_METADATA_URI_V4"
VERSION = "2026-11-24T10:15:00Z"


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _run(*args, **kwargs):
    return runner.invoke(app, ["pipeline", "topics", *args], **kwargs)


def _propositions_output(key: str, department: str = "HMRC") -> dict:
    return asdict(
        PropositionsOutput(
            key=key,
            source_name=SOURCE,
            version=VERSION,
            fingerprint="prop-fp",
            code_version="prop-1",
            proposed_at="2026-12-18T10:00:00+00:00",
            chunks=[
                {
                    "id_": f"{key}#{i}",
                    "text": f"Chunk {i}.",
                    "metadata": {
                        "department_name": department,
                        PROPOSITIONS_METADATA_KEY: ["Title", f"Chunk {i} proposed."],
                    },
                    "relationships": {},
                    "class_name": "TextNode",
                }
                for i in range(2)
            ],
        )
    )


class FakeExtractor:
    """Stands in for `ChunkTopicExtractor`: one topic per chunk, or the error set on the class."""

    fingerprint = "fp-test"
    calls = 0
    classifications: list[str] = []
    error: Exception | None = None

    def __init__(self, llm, config, entity_classifications):
        FakeExtractor.classifications = list(entity_classifications)

    @staticmethod
    def render(node):
        return f"PROMPT {node.text}"

    @staticmethod
    def parse(answer):
        return {"topics": [{"value": line, "entities": []} for line in answer.split("\n") if line]}

    @staticmethod
    def count(collection):
        return len(collection["topics"])

    def __call__(self, nodes):
        FakeExtractor.calls += len(nodes)
        if FakeExtractor.error:
            raise FakeExtractor.error
        return [{"topics": [{"value": f"topic of {n.text}", "entities": []}]} for n in nodes]


@pytest.fixture(autouse=True)
def _fakes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ECS_MARKER, raising=False)
    FakeExtractor.calls, FakeExtractor.error, FakeExtractor.classifications = 0, None, []
    with (
        patch("dia.extraction.topics.ChunkTopicExtractor", FakeExtractor),
        patch("dia.extraction.llm.build_llm", return_value=object()),
        patch("dia.cli_helpers.detect_environment", return_value=DEV),
    ):
        yield


@pytest.fixture
def topics_ledger(tmp_path):
    """Stands in for `open_ledger`, which would read the real table."""
    local = LocalLedger(tmp_path / "topics-ledger")
    with patch("dia.pipeline_ledger.open_ledger", return_value=local) as opened:
        local.opened = opened
        yield local


@pytest.fixture
def local_propositions():
    """What a local `dia pipeline propositions` run leaves: output files and a ledger."""
    ledger = LocalLedger(Path("output/ledger"))
    for key in ("files/a.pdf", "files/b.pdf"):
        path = Path("output/propositions") / SOURCE / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_propositions_output(key)))
        ledger.record(
            [LedgerRecord.done(SOURCE, Stage.PROPOSITIONS, key, VERSION, code_version="p", output_location=str(path))]
        )


def test_a_local_run_writes_only_under_output_and_records_the_document(local_propositions, topics_ledger):
    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 0, result.output
    written = list(Path("output/topics").rglob("*.json"))
    assert len(written) == 1
    payload = json.loads(written[0].read_text())
    assert payload["fingerprint"] == "fp-test"
    assert payload["chunks"][0]["metadata"][TOPICS_METADATA_KEY]["topics"][0]["value"] == "topic of Chunk 0."
    assert payload["chunks"][0]["metadata"][PROPOSITIONS_METADATA_KEY] == ["Title", "Chunk 0 proposed."]
    assert [(r.status, r.version) for r in topics_ledger.records(SOURCE, Stage.TOPICS)] == [(Status.DONE, VERSION)]
    out = _plain(result.output)
    assert re.search(r"attempted:\s+1", out)
    assert re.search(r"topics written:\s+2", out)
    assert "Propositions: output/propositions/gats_business_cases/" in out


def test_the_model_is_told_the_classifications_of_the_sources_document_type(local_propositions, topics_ledger):
    from dia.document_types import DocumentType

    _run("--limit", "1", "--input", "local")

    assert FakeExtractor.classifications == DocumentType.BUSINESS_CASE.entity_classifications


def test_the_ledger_is_opened_for_a_local_run_of_this_stage(local_propositions, topics_ledger):
    _run("--limit", "1", "--input", "local", "--ignore-ledger")

    kwargs = topics_ledger.opened.call_args.kwargs
    assert topics_ledger.opened.call_args.args[:2] == (SOURCE, Stage.TOPICS)
    assert (kwargs["remote"], kwargs["ignore_ledger"]) == (False, True)


def test_a_second_run_does_nothing(local_propositions, topics_ledger):
    _run("--limit", "2", "--input", "local")
    FakeExtractor.calls = 0

    result = _run("--limit", "2", "--input", "local")

    assert FakeExtractor.calls == 0
    assert re.search(r"already done:\s+2", _plain(result.output))


def test_a_document_the_model_rejects_is_listed_as_failed(local_propositions, topics_ledger):
    FakeExtractor.error = DocumentExtractionError("a chunk is over the limit")

    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 0
    assert "a chunk is over the limit" in result.output
    assert [r.status for r in topics_ledger.records(SOURCE, Stage.TOPICS)] == [Status.FAILED]


def test_a_model_error_stops_the_run_with_exit_code_1(local_propositions, topics_ledger):
    FakeExtractor.error = ModelError("throttled")

    result = _run("--limit", "2", "--input", "local")

    assert result.exit_code == 1
    assert "The run stopped" in result.output
    assert topics_ledger.records(SOURCE, Stage.TOPICS) == []


def test_departments_are_passed_to_the_stage(local_propositions, topics_ledger):
    result = _run("--limit", "2", "--input", "local", "--departments", "Home Office")

    assert re.search(r"other departments:\s+2", _plain(result.output))
    assert FakeExtractor.calls == 0


def test_the_default_input_is_the_real_propositions_ledger(topics_ledger):
    with patch("dia.pipeline_ledger.DynamoLedger.from_names") as real:
        real.return_value.records.return_value = []
        result = _run("--limit", "1")

    assert result.exit_code == 0, result.output
    assert "Propositions: s3://gds-idea-dia-graph-raw-dev/gats_business_cases/" in result.output
    real.return_value.records.assert_called_once_with(SOURCE, Stage.PROPOSITIONS)


class TestEstimate:
    def test_it_needs_no_limit_and_does_not_call_the_model_or_write(self, local_propositions, topics_ledger):
        with patch("dia.extraction.llm.build_llm") as build:
            result = _run("--estimate", "--input", "local")

        assert result.exit_code == 0, result.output
        out = _plain(result.output)
        assert re.search(r"documents:\s+2", out)
        assert re.search(r"chunks \(one model call each\):\s+4", out)
        assert "cost (about)" in out
        build.assert_not_called()
        assert FakeExtractor.calls == 0
        assert not Path("output/topics").exists()
        assert topics_ledger.records(SOURCE, Stage.TOPICS) == []

    def test_it_follows_the_limit(self, local_propositions, topics_ledger):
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
        assert _run("--remote", "--limit", "1", *args).exit_code == 2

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
    def test_the_default_model_is_used_when_none_is_given(self, local_propositions, topics_ledger):
        result = _run("--limit", "1", "--input", "local")

        assert "Model:" in result.output and "eu.anthropic.claude-sonnet-4-6" in result.output

    def test_an_approved_model_can_be_chosen(self, local_propositions, topics_ledger):
        result = _run("--limit", "1", "--input", "local", "--model", "eu.anthropic.claude-opus-5")

        assert result.exit_code == 0, result.output
        assert "eu.anthropic.claude-opus-5" in result.output

    def test_the_estimate_is_priced_for_the_chosen_model(self, local_propositions, topics_ledger):
        sonnet = _run("--estimate", "--input", "local").output
        opus = _run("--estimate", "--input", "local", "--model", "eu.anthropic.claude-opus-5").output

        cost = lambda out: float(re.search(r"cost \(about\):\s+£([\d.,]+)", _plain(out)).group(1).replace(",", ""))  # noqa: E731
        assert cost(opus) > cost(sonnet)

    def test_a_model_that_is_not_approved_is_refused(self):
        result = _run("--limit", "1", "--model", "eu.anthropic.claude-haiku-4-5")

        assert result.exit_code == 2
        assert "is not one of" in _plain(result.output)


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
        launch.assert_called_once_with(["pipeline", "topics", "--limit", "10"], wait=True)

    def test_in_dev_without_a_limit_it_warns_and_defaults_to_no(self):
        result, launch = _remote(environment=DEV, answer="\n")

        assert result.exit_code != 0 and "No --limit" in result.output
        launch.assert_not_called()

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
                "pipeline", "topics", "--limit", "4", "--departments", "A,B",
                "--model", "eu.anthropic.claude-opus-5", "--retry-failed",
            ],
            wait=False,
        )  # fmt: skip


# --- inside a task ---


@pytest.fixture
def in_task(monkeypatch, tmp_path):
    """A task in dev: graph-raw is moto, the ledger is a local file, Bedrock is scripted, and the model is a fake."""
    import boto3
    from moto import mock_aws

    monkeypatch.setenv(ECS_MARKER, "http://169.254.170.2/v4/x")
    FakeBatchService.instances, FakeBatchService.submitted, FakeBatchService.finished = [], [], {}
    names = Names(DEV)
    ledger = LocalLedger(tmp_path / "real-ledger")
    with (
        mock_aws(),
        patch("dia.pipeline_ledger.DynamoLedger.from_names", return_value=ledger),
        patch("dia.runtime_config.RuntimeConfig.load", return_value=runtime_config()),
        patch("dia.extraction.batch.BedrockBatch", FakeBatchService),
        patch("dia.extraction.topics.ChunkTopicExtractor", FakeExtractor),
    ):
        s3 = boto3.client("s3", region_name="eu-west-2")
        graph_raw = names(Bucket.GRAPH_RAW)
        s3.create_bucket(Bucket=graph_raw, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        key = f"propositions/{SOURCE}/files/a.pdf.json"
        s3.put_object(Bucket=graph_raw, Key=key, Body=json.dumps(_propositions_output("files/a.pdf")))
        ledger.record(
            [
                LedgerRecord.done(
                    SOURCE,
                    Stage.PROPOSITIONS,
                    "files/a.pdf",
                    VERSION,
                    code_version="p",
                    output_location=f"s3://{graph_raw}/{key}",
                )
            ]
        )
        yield SimpleNamespace(s3=s3, ledger=ledger, graph_raw=graph_raw)


def _topics_keys(in_task):
    listing = in_task.s3.list_objects_v2(Bucket=in_task.graph_raw, Prefix="topics/")
    return [o["Key"] for o in listing.get("Contents", [])]


class TestInATask:
    def test_the_first_run_submits_a_job_for_the_propositions_and_writes_nothing(self, in_task):
        result = _run()

        assert result.exit_code == 0, result.output
        (requests,) = FakeBatchService.submitted
        assert [(r.record_id, r.prompt) for r in requests] == [
            ("files/a.pdf#0", "PROMPT Chunk 0."),
            ("files/a.pdf#1", "PROMPT Chunk 1."),
        ]
        (record,) = in_task.ledger.records(SOURCE, Stage.TOPICS)
        assert (record.status, record.job_arn) == (Status.SUBMITTED, "arn:job/1")
        assert _topics_keys(in_task) == []
        out = _plain(result.output)
        assert f"Input:     s3://{in_task.graph_raw}/propositions/{SOURCE}/" in out
        assert f"Output:    s3://{in_task.graph_raw}/topics/{SOURCE}/" in out
        assert re.search(r"done by the propositions stage:\s+1", out)

    def test_the_batch_settings_use_the_topics_folders_and_the_role_from_the_runtime_config(self, in_task):
        _run()

        (batch,) = FakeBatchService.instances
        assert batch.settings.role_arn == "arn:aws:iam::111122223333:role/dia-batch-inference-dev"
        assert batch.settings.key_prefix == f"topics/{SOURCE}"
        assert batch.settings.job_name_prefix == "dia-topics-dev"
        assert batch.settings.timeout_hours == 168

    def test_the_classifications_are_those_of_the_sources_document_type(self, in_task):
        from dia.document_types import DocumentType

        _run()

        assert FakeExtractor.classifications == DocumentType.BUSINESS_CASE.entity_classifications

    def test_a_second_run_with_the_job_still_running_does_nothing(self, in_task):
        _run()

        result = _run()

        assert len(FakeBatchService.submitted) == 1
        assert re.search(r"still running:\s+1", _plain(result.output))

    def test_a_run_after_the_job_finished_writes_to_graph_raw_and_records_it_done(self, in_task):
        _run()
        FakeBatchService.finished["arn:job/1"] = {"files/a.pdf#0": "Funding", "files/a.pdf#1": "Costs"}

        result = _run()

        assert result.exit_code == 0, result.output
        key = f"topics/{SOURCE}/files/a.pdf.json"
        assert _topics_keys(in_task) == [key]
        chunks = json.loads(in_task.s3.get_object(Bucket=in_task.graph_raw, Key=key)["Body"].read())["chunks"]
        assert [c["metadata"][TOPICS_METADATA_KEY]["topics"][0]["value"] for c in chunks] == ["Funding", "Costs"]
        assert chunks[0]["metadata"][PROPOSITIONS_METADATA_KEY] == ["Title", "Chunk 0 proposed."]
        (record,) = in_task.ledger.records(SOURCE, Stage.TOPICS)
        assert record.status is Status.DONE
        assert record.output_location == f"s3://{in_task.graph_raw}/{key}"

    def test_an_answer_with_no_topics_fails_the_document(self, in_task):
        _run()
        FakeBatchService.finished["arn:job/1"] = {"files/a.pdf#0": "", "files/a.pdf#1": ""}

        result = _run()

        assert "no topics" in result.output
        assert _topics_keys(in_task) == []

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
        assert in_task.ledger.records(SOURCE, Stage.TOPICS) == []
