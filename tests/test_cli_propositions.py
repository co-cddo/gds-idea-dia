"""Tests for `dia pipeline propositions`: the options, and a local run against fake chunk outputs."""

import json
import re
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest
from gds_idea_cdk_constructs import DeploymentEnvironment
from graphrag_toolkit.lexical_graph.errors import ModelError
from typer.testing import CliRunner

from dia.cli import app
from dia.extraction.errors import DocumentExtractionError
from dia.extraction.propositions import PROPOSITIONS_METADATA_KEY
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


class FakeExtractor:
    """Stands in for `PropositionExtractor`: two propositions per chunk, or the error set on the class."""

    fingerprint = "fp-test"
    calls = 0
    error: Exception | None = None

    def __init__(self, llm, config):
        pass

    def __call__(self, nodes):
        FakeExtractor.calls += len(nodes)
        if FakeExtractor.error:
            raise FakeExtractor.error
        return [["Title", f"{n.text} proposed"] for n in nodes]


@pytest.fixture(autouse=True)
def _fakes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ECS_MARKER, raising=False)
    FakeExtractor.calls, FakeExtractor.error = 0, None
    with (
        patch("dia.extraction.propositions.PropositionExtractor", FakeExtractor),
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
    FakeExtractor.calls = 0

    result = _run("--limit", "2", "--input", "local")

    assert FakeExtractor.calls == 0
    assert re.search(r"already done:\s+2", _plain(result.output))


def test_a_document_the_model_rejects_is_listed_as_failed(local_chunks, prop_ledger):
    FakeExtractor.error = DocumentExtractionError("a chunk is over the limit")

    result = _run("--limit", "1", "--input", "local")

    assert result.exit_code == 0
    assert "a chunk is over the limit" in result.output
    assert [r.status for r in prop_ledger.records(SOURCE, Stage.PROPOSITIONS)] == [Status.FAILED]


def test_a_model_error_stops_the_run_with_exit_code_1(local_chunks, prop_ledger):
    FakeExtractor.error = ModelError("throttled")

    result = _run("--limit", "2", "--input", "local")

    assert result.exit_code == 1
    assert "The run stopped" in result.output
    assert prop_ledger.records(SOURCE, Stage.PROPOSITIONS) == []


def test_departments_are_passed_to_the_stage(local_chunks, prop_ledger):
    result = _run("--limit", "2", "--input", "local", "--departments", "Home Office")

    assert re.search(r"other departments:\s+2", _plain(result.output))
    assert FakeExtractor.calls == 0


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
        assert FakeExtractor.calls == 0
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

    def test_it_cannot_run_in_a_task_yet(self, monkeypatch):
        monkeypatch.setenv(ECS_MARKER, "http://169.254.170.2/v4/x")

        result = _run("--limit", "1")

        assert result.exit_code == 2
        assert "cannot run in a task" in _plain(result.output)

    @pytest.mark.parametrize("flag", ["--remote", "--yes", "--no-wait"])
    def test_remote_options_do_not_exist_yet(self, flag):
        assert _run("--limit", "1", flag).exit_code == 2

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
        assert "is not one of" in _plain(result.output)
