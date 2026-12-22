"""Tests for `dia pipeline text`: the options, the confirmations, and a run against a fake bucket."""

import json
import re
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
from botocore.exceptions import ClientError
from gds_idea_cdk_constructs import DeploymentEnvironment
from moto import mock_aws
from typer.testing import CliRunner

from dia.cli import app
from dia.cli_helpers import remote_run_warning
from dia.naming import Bucket, Names
from dia.pipeline_ledger import LocalLedger, Stage
from dia.runtime_config import RuntimeConfig
from dia.sources.definitions import SOURCES

runner = CliRunner()

SOURCE = "gats_business_cases"
PROD = DeploymentEnvironment.PRODUCTION
DEV = DeploymentEnvironment.DEVELOPMENT
SOURCE_BUCKET = SOURCES[SOURCE].location.bucket.prod
ROLE = "arn:aws:iam::000000000000:role/fake-cross-account-role"
PDF = (Path(__file__).parent / "fixtures" / "sample.pdf").read_bytes()
ECS_MARKER = "ECS_CONTAINER_METADATA_URI_V4"


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _run(*args, **kwargs):
    return runner.invoke(app, ["pipeline", "text", *args], **kwargs)


def _label(**attributes) -> bytes:
    return json.dumps({"metadataAttributes": {"document_type": "business_case", **attributes}}).encode()


def _config(role=ROLE) -> RuntimeConfig:
    return RuntimeConfig(
        neptune_endpoint="neptune.example",
        opensearch_endpoint="search.example",
        cluster_name="cluster",
        task_definition_arn="arn:task",
        subnet_ids=["subnet-1"],
        security_group_id="sg-1",
        log_group="/dia-task-dev",
        batch_role_arn="arn:aws:iam::111122223333:role/dia-batch-inference-dev",
        cross_account_role_arn=role,
    )


@pytest.fixture
def s3(monkeypatch, tmp_path):
    """A fake source bucket with two labelled PDFs and a deck, and the current directory in tmp_path."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ECS_MARKER, raising=False)
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(Bucket=SOURCE_BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        for name, date in (("a.pdf", 20261101), ("b.pdf", 20240101)):
            client.put_object(Bucket=SOURCE_BUCKET, Key=f"files/{name}", Body=PDF)
            client.put_object(Bucket=SOURCE_BUCKET, Key=f"files/{name}.metadata.json", Body=_label(date=date))
        client.put_object(Bucket=SOURCE_BUCKET, Key="files/deck.pptx", Body=b"x")
        yield client


@pytest.fixture
def ledger(tmp_path):
    """Stands in for `open_ledger`, which would read the real table."""
    local = LocalLedger(tmp_path / "ledger")
    with patch("dia.pipeline_ledger.open_ledger", return_value=local) as opened:
        local.opened = opened
        yield local


def _as(environment):
    return patch("dia.cli_helpers.detect_environment", return_value=environment)


# --- a local run ---


def test_a_local_run_writes_only_under_output_and_prints_what_it_did(s3, ledger):
    with _as(PROD):
        result = _run()

    assert result.exit_code == 0, result.output
    written = Path("output/text-extracted") / SOURCE / "files" / "a.pdf.json"
    assert "sample document" in json.loads(written.read_text())["text"]
    records = ledger.records(SOURCE, Stage.TEXT)
    assert sorted(r.document_key for r in records) == ["files/a.pdf", "files/b.pdf"]
    out = _plain(result.output)
    assert "output/text-extracted/gats_business_cases/" in out
    assert re.search(r"PDF and Word files:\s+2", out)
    assert re.search(r"done:\s+2", out)
    assert ".pptx 1" in out


def test_a_local_run_uses_a_copy_of_the_ledger_not_the_real_table(s3, ledger):
    with _as(PROD):
        _run("--retry-failed", "--ignore-ledger")

    kwargs = ledger.opened.call_args.kwargs
    assert (kwargs["remote"], kwargs["ignore_ledger"]) == (False, True)
    assert ledger.opened.call_args.args == (SOURCE, Stage.TEXT)


def test_limit_and_departments_are_passed_to_the_stage(s3, ledger):
    s3.put_object(
        Bucket=SOURCE_BUCKET, Key="files/a.pdf.metadata.json", Body=_label(date=20261101, department_name="Home Office")
    )

    with _as(PROD):
        result = _run("--limit", "5", "--departments", "home office, Nowhere")

    assert result.exit_code == 0, result.output
    assert [r.document_key for r in ledger.records(SOURCE, Stage.TEXT)] == ["files/a.pdf"]
    assert "'Nowhere'" in result.output


def test_failures_and_bad_labels_are_listed_and_the_exit_code_is_still_zero(s3, ledger):
    s3.put_object(Bucket=SOURCE_BUCKET, Key="files/bad.pdf", Body=b"not a pdf")
    s3.put_object(Bucket=SOURCE_BUCKET, Key="files/bad.pdf.metadata.json", Body=_label())
    s3.put_object(Bucket=SOURCE_BUCKET, Key="files/odd.pdf", Body=PDF)
    s3.put_object(Bucket=SOURCE_BUCKET, Key="files/odd.pdf.metadata.json", Body=b'{"metadataAttributes": {"x": 1}}')

    with _as(PROD):
        result = _run()

    out = _plain(result.output)
    assert result.exit_code == 0, out
    assert "files/bad.pdf:" in out
    assert "skipped until the document changes" in out
    assert "files/odd.pdf:" in out
    assert "fix the label" in out


def test_a_failure_while_setting_up_does_not_claim_documents_were_recorded(s3, ledger):
    denied = ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}, "Query")
    ledger.opened.side_effect = denied

    with _as(PROD):
        result = _run()

    assert result.exit_code == 1
    assert "could not start the run" in result.output
    assert "AccessDenied" in result.output
    assert "stay recorded" not in result.output


def test_an_s3_error_stops_the_run_with_a_message_and_exit_code_1(s3, ledger):
    denied = ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}, "ListObjectsV2")
    with _as(PROD), patch("dia.pipeline.text_stage.run_text_stage", side_effect=denied):
        result = _run()

    assert result.exit_code == 1
    assert "AccessDenied" in result.output
    assert "Documents recorded before the error stay recorded" in result.output
    assert "Traceback" not in result.output


def test_a_failed_local_write_stops_the_run_with_a_message_not_a_traceback(s3, ledger):
    with _as(PROD), patch("dia.pipeline.text_stage.run_text_stage", side_effect=OSError("disk full")):
        result = _run()

    assert result.exit_code == 1
    assert "disk full" in result.output
    assert "Traceback" not in result.output


def test_more_than_ten_failures_point_to_the_ledger_command_with_its_source(s3, ledger):
    for n in range(12):
        s3.put_object(Bucket=SOURCE_BUCKET, Key=f"files/bad{n}.pdf", Body=b"not a pdf")
        s3.put_object(Bucket=SOURCE_BUCKET, Key=f"files/bad{n}.pdf.metadata.json", Body=_label())

    with _as(PROD):
        result = _run()

    assert "and 2 more: dia pipeline ledger list --source gats_business_cases --stage text --failed" in _plain(
        result.output
    )


# --- reading in dev goes through the cross-account role ---


def test_in_dev_the_role_from_the_runtime_config_is_used_with_its_own_session_name(s3, ledger):
    with (
        _as(DEV),
        patch("dia.runtime_config.RuntimeConfig.load", return_value=_config()),
        patch("dia.sources.access.reader_client", return_value=s3) as client,
    ):
        result = _run()

    assert result.exit_code == 0, result.output
    assert client.call_args.args[1] == ROLE
    assert client.call_args.args[0].cross_account is True
    assert client.call_args.kwargs["session_name"] == "dia-text"
    assert "through the cross-account role" in result.output


def test_in_dev_a_runtime_config_with_no_role_is_an_error(s3, ledger):
    with _as(DEV), patch("dia.runtime_config.RuntimeConfig.load", return_value=_config(role=None)):
        result = _run()

    assert result.exit_code == 1
    assert "runtime config has none" in result.output


# --- inside a task ---


def test_inside_a_task_it_uses_the_real_ledger_and_writes_to_the_text_extracted_bucket(s3, ledger, monkeypatch):
    monkeypatch.setenv(ECS_MARKER, "http://169.254.170.2/v4/x")
    bucket = Names(PROD)(Bucket.TEXT_EXTRACTED)
    s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})

    with _as(PROD):
        result = _run()

    assert result.exit_code == 0, result.output
    assert ledger.opened.call_args.kwargs["remote"] is True
    body = s3.get_object(Bucket=bucket, Key=f"{SOURCE}/files/a.pdf.json")["Body"].read()
    assert json.loads(body)["key"] == "files/a.pdf"
    assert not Path("output/text-extracted").exists()
    record = {r.document_key: r for r in ledger.records(SOURCE, Stage.TEXT)}["files/a.pdf"]
    assert record.output_location == f"s3://{bucket}/{SOURCE}/files/a.pdf.json"


def test_remote_cannot_be_used_inside_a_task(s3, ledger, monkeypatch):
    monkeypatch.setenv(ECS_MARKER, "x")

    assert _run("--remote").exit_code != 0


# --- the options ---


@pytest.mark.parametrize(
    "args",
    [
        ["--yes"],
        ["--no-wait"],
        ["--remote", "--ignore-ledger"],
        ["--departments", " , "],
        ["--limit", "0"],
    ],
)
def test_bad_option_combinations_are_usage_errors_and_nothing_runs(s3, ledger, args):
    with _as(PROD):
        result = _run(*args)

    assert result.exit_code == 2
    assert ledger.records(SOURCE, Stage.TEXT) == []
    ledger.opened.assert_not_called()


def test_ignore_ledger_is_refused_inside_a_task(s3, ledger, monkeypatch):
    monkeypatch.setenv(ECS_MARKER, "x")

    assert _run("--ignore-ledger").exit_code == 2


# --- --remote and the confirmations ---


def _remote(*args, environment, answer=None):
    with _as(environment), patch("dia.cli._run_remote") as launch:
        result = _run("--remote", *args, input=answer)
    return result, launch


def test_remote_in_dev_with_a_limit_starts_the_task_without_asking():
    result, launch = _remote("--limit", "10", environment=DEV)

    assert result.exit_code == 0, result.output
    assert "[y/N]" not in result.output
    launch.assert_called_once_with(["pipeline", "text", "--limit", "10"], wait=True)


def test_remote_in_dev_without_a_limit_warns_and_defaults_to_no():
    result, launch = _remote(environment=DEV, answer="\n")

    assert result.exit_code != 0
    assert "No --limit" in result.output
    assert "[y/N]" in result.output
    launch.assert_not_called()


def test_remote_in_dev_without_a_limit_starts_if_the_answer_is_yes():
    result, launch = _remote(environment=DEV, answer="y\n")

    assert result.exit_code == 0, result.output
    launch.assert_called_once_with(["pipeline", "text"], wait=True)


def test_remote_in_prod_always_asks_even_with_a_limit():
    result, launch = _remote("--limit", "3", environment=PROD, answer="n\n")

    assert "PRODUCTION" in result.output
    launch.assert_not_called()


def test_yes_skips_the_confirmation_in_prod_and_dev():
    for environment in (DEV, PROD):
        result, launch = _remote("--yes", environment=environment)

        assert "[y/N]" not in result.output
        launch.assert_called_once()


def test_the_task_gets_the_options_but_never_remote_or_yes():
    result, launch = _remote(
        "--limit", "4", "--departments", "A,B", "--retry-failed", "--yes", "--no-wait", environment=DEV
    )

    assert result.exit_code == 0, result.output
    launch.assert_called_once_with(
        ["pipeline", "text", "--limit", "4", "--departments", "A,B", "--retry-failed"], wait=False
    )


# --- the rule ---


@pytest.mark.parametrize(
    ("environment", "limit", "warns"),
    [(PROD, None, True), (PROD, 10, True), (DEV, None, True), (DEV, 10, False)],
)
def test_remote_run_warning(environment, limit, warns):
    assert (remote_run_warning(environment, limit) is not None) is warns


def test_remote_run_warning_in_production_without_a_limit_gives_both_reasons():
    warning = remote_run_warning(PROD, None)

    assert warning is not None
    assert "PRODUCTION" in warning
    assert "No --limit" in warning


def test_remote_run_warning_in_production_with_a_limit_gives_only_the_environment():
    warning = remote_run_warning(PROD, 10)

    assert warning is not None
    assert "PRODUCTION" in warning
    assert "No --limit" not in warning
