"""Tests for dia.extraction.batch, with a fake Bedrock and S3 from moto."""

import json

import boto3
import pytest
from moto import mock_aws

from dia.config import ExtractionConfig
from dia.extraction.batch import (
    MIN_RECORDS_PER_JOB,
    PADDING_PREFIX,
    BatchError,
    BatchRecord,
    BatchSettings,
    BedrockBatch,
    JobRef,
    JobState,
)

BUCKET = "gds-idea-dia-batch-dev"
ROLE = "arn:aws:iam::111122223333:role/dia-batch-inference-dev"
SONNET = ExtractionConfig()
OPUS = ExtractionConfig(extraction_model="eu.anthropic.claude-opus-5")
SETTINGS = BatchSettings(
    role_arn=ROLE, bucket=BUCKET, key_prefix="propositions/src", job_name_prefix="dia-propositions"
)


class FakeBedrock:
    """Stands in for the `bedrock` client: remembers the job it was asked to create, and answers for its status."""

    def __init__(self, s3):
        self._s3 = s3
        self.created: list[dict] = []
        self.status = "InProgress"
        self.message: str | None = None

    def create_model_invocation_job(self, **kwargs):
        self.created.append(kwargs)
        return {"jobArn": f"arn:aws:bedrock:eu-west-2:111122223333:model-invocation-job/job{len(self.created)}"}

    def get_model_invocation_job(self, jobIdentifier):  # noqa: N803
        response = {"jobArn": jobIdentifier, "status": self.status}
        if self.message:
            response["message"] = self.message
        return response

    def finish(self, answers=None, *, drop=(), error=(), stop_reason="end_turn"):
        """Write the output file Bedrock would: one line for each input record, answered from `answers`."""
        job = self.created[-1]
        uri = job["inputDataConfig"]["s3InputDataConfig"]["s3Uri"].removeprefix(f"s3://{BUCKET}/")
        out = job["outputDataConfig"]["s3OutputDataConfig"]["s3Uri"].removeprefix(f"s3://{BUCKET}/")
        lines = []
        for raw in self._s3.get_object(Bucket=BUCKET, Key=uri)["Body"].read().decode().splitlines():
            record = json.loads(raw)
            rid = record["recordId"]
            if rid in drop:
                continue
            if rid in error:
                lines.append(json.dumps({"recordId": rid, "modelInput": record["modelInput"], "error": {"code": 500}}))
                continue
            text = (answers or {}).get(rid, f"answer to {rid}")
            output = {
                "content": [{"type": "text", "text": text}],
                "stop_reason": stop_reason,
            }
            lines.append(json.dumps({"recordId": rid, "modelInput": record["modelInput"], "modelOutput": output}))
        job_id = f"job{len(self.created)}"
        self._s3.put_object(Bucket=BUCKET, Key=f"{out}{job_id}/records.jsonl.out", Body="\n".join(lines).encode())
        self._s3.put_object(Bucket=BUCKET, Key=f"{out}{job_id}/manifest.json.out", Body=b'{"totalRecordCount": 1}')
        self.status = "Completed"


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        yield client


@pytest.fixture
def bedrock(s3):
    return FakeBedrock(s3)


def _batch(s3, bedrock, config=SONNET, settings=SETTINGS):
    return BedrockBatch(bedrock, s3, config, settings)


def _records(n, prefix="aws::chunk"):
    return [BatchRecord(f"{prefix}-{i}", f"Prompt {i}.") for i in range(n)]


def _input_lines(s3, bedrock):
    job = bedrock.created[-1]
    key = job["inputDataConfig"]["s3InputDataConfig"]["s3Uri"].removeprefix(f"s3://{BUCKET}/")
    return [json.loads(line) for line in s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode().splitlines()]


class TestSubmit:
    def test_it_creates_one_job_with_the_models_role_and_files(self, s3, bedrock):
        submission = _batch(s3, bedrock).submit(_records(150))

        (job,) = bedrock.created
        assert job["modelId"] == "eu.anthropic.claude-sonnet-4-6"
        assert job["roleArn"] == ROLE
        assert job["timeoutDurationInHours"] == 24
        assert job["jobName"].startswith("dia-propositions-")
        assert job["inputDataConfig"]["s3InputDataConfig"]["s3Uri"].startswith(f"s3://{BUCKET}/propositions/src/")
        assert submission.job.job_arn.endswith("job1")

    def test_a_job_name_is_one_bedrock_accepts(self, s3, bedrock):
        import re

        _batch(s3, bedrock).submit(_records(150))

        assert re.fullmatch(r"[a-zA-Z0-9]{1,63}(-*[a-zA-Z0-9+\-.]){0,63}", bedrock.created[0]["jobName"])

    def test_each_job_gets_its_own_folder_and_idempotency_token(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        batch.submit(_records(150))
        batch.submit(_records(150))

        first, second = bedrock.created
        assert first["jobName"] != second["jobName"]
        assert first["clientRequestToken"] != second["clientRequestToken"]
        assert first["inputDataConfig"] != second["inputDataConfig"]

    def test_the_timeout_follows_the_settings(self, s3, bedrock):
        settings = BatchSettings(ROLE, BUCKET, "p", "dia-x", timeout_hours=72)

        _batch(s3, bedrock, settings=settings).submit(_records(150))

        assert bedrock.created[0]["timeoutDurationInHours"] == 72

    def test_each_record_is_one_anthropic_request(self, s3, bedrock):
        _batch(s3, bedrock).submit([BatchRecord("aws::a", "Hello there.")] + _records(149))

        first = _input_lines(s3, bedrock)[0]
        assert first["recordId"] == "aws::a"
        assert first["modelInput"] == {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": SONNET.max_tokens,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello there."}]}],
        }

    def test_a_model_that_takes_no_temperature_gets_none_and_thinking_off(self, s3, bedrock):
        _batch(s3, bedrock, OPUS).submit(_records(150))

        body = _input_lines(s3, bedrock)[0]["modelInput"]
        assert "temperature" not in body
        assert body["thinking"] == {"type": "disabled"}
        assert bedrock.created[0]["modelId"] == "eu.anthropic.claude-opus-5"

    def test_a_model_that_thinks_by_default_is_the_only_one_told_not_to(self, s3, bedrock):
        _batch(s3, bedrock).submit(_records(150))

        assert "thinking" not in _input_lines(s3, bedrock)[0]["modelInput"]

    def test_a_model_that_takes_a_temperature_needs_one(self, s3, bedrock):
        with pytest.raises(ValueError, match="temperature"):
            _batch(s3, bedrock, ExtractionConfig(temperature=None))


class TestPadding:
    def test_a_small_job_is_padded_up_to_the_minimum(self, s3, bedrock):
        submission = _batch(s3, bedrock).submit(_records(3))

        lines = _input_lines(s3, bedrock)
        assert len(lines) == MIN_RECORDS_PER_JOB
        assert (submission.records, submission.padding) == (3, MIN_RECORDS_PER_JOB - 3)
        assert sum(line["recordId"].startswith(PADDING_PREFIX) for line in lines) == submission.padding

    def test_a_job_at_the_minimum_has_no_padding(self, s3, bedrock):
        submission = _batch(s3, bedrock).submit(_records(MIN_RECORDS_PER_JOB))

        assert (submission.padding, len(_input_lines(s3, bedrock))) == (0, MIN_RECORDS_PER_JOB)

    def test_a_bigger_job_has_no_padding(self, s3, bedrock):
        assert _batch(s3, bedrock).submit(_records(250)).padding == 0

    def test_a_filler_request_is_cheap_and_uses_the_models_settings(self, s3, bedrock):
        _batch(s3, bedrock, OPUS).submit(_records(1))

        filler = [r for r in _input_lines(s3, bedrock) if r["recordId"].startswith(PADDING_PREFIX)][0]["modelInput"]
        assert filler["max_tokens"] <= 16
        assert "temperature" not in filler and filler["thinking"] == {"type": "disabled"}

    def test_padding_ids_are_unique(self, s3, bedrock):
        _batch(s3, bedrock).submit(_records(1))

        ids = [r["recordId"] for r in _input_lines(s3, bedrock)]
        assert len(set(ids)) == len(ids)


class TestBadRecords:
    def test_no_records_is_refused(self, s3, bedrock):
        with pytest.raises(ValueError, match="at least one"):
            _batch(s3, bedrock).submit([])

    def test_a_repeated_id_is_refused(self, s3, bedrock):
        with pytest.raises(ValueError, match="unique"):
            _batch(s3, bedrock).submit([BatchRecord("a", "x"), BatchRecord("a", "y")])

    def test_an_empty_id_is_refused(self, s3, bedrock):
        with pytest.raises(ValueError, match="an ID"):
            _batch(s3, bedrock).submit([BatchRecord("", "x")])

    def test_an_id_that_looks_like_padding_is_refused(self, s3, bedrock):
        with pytest.raises(ValueError, match="must not start"):
            _batch(s3, bedrock).submit([BatchRecord("padding-000001", "x")])

    def test_nothing_is_uploaded_or_created_for_a_refused_job(self, s3, bedrock):
        with pytest.raises(ValueError):
            _batch(s3, bedrock).submit([BatchRecord("a", "x"), BatchRecord("a", "y")])

        assert s3.list_objects_v2(Bucket=BUCKET).get("Contents") is None and bedrock.created == []


class TestStatus:
    @pytest.mark.parametrize(
        ("bedrock_status", "state"),
        [
            ("Submitted", JobState.RUNNING),
            ("Validating", JobState.RUNNING),
            ("Scheduled", JobState.RUNNING),
            ("InProgress", JobState.RUNNING),
            ("Stopping", JobState.RUNNING),
            ("Completed", JobState.FINISHED),
            ("PartiallyCompleted", JobState.FINISHED),
            ("Failed", JobState.FAILED),
            ("Stopped", JobState.FAILED),
            ("Expired", JobState.FAILED),
        ],
    )
    def test_bedrocks_words_map_to_what_a_stage_does_next(self, s3, bedrock, bedrock_status, state):
        bedrock.status = bedrock_status

        assert _batch(s3, bedrock).status(JobRef("arn:job", "m")).state is state

    def test_the_message_and_bedrocks_own_status_come_through(self, s3, bedrock):
        bedrock.status, bedrock.message = "Failed", "input file is not valid JSONL"

        status = _batch(s3, bedrock).status(JobRef("arn:job", "m"))

        assert (status.message, status.bedrock_status) == ("input file is not valid JSONL", "Failed")

    def test_a_status_it_does_not_know_is_an_error_and_not_a_guess(self, s3, bedrock):
        bedrock.status = "Pondering"

        with pytest.raises(BatchError, match="Pondering"):
            _batch(s3, bedrock).status(JobRef("arn:job", "m"))


class TestCollect:
    def test_each_real_record_gets_its_answer(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit([BatchRecord("aws::a", "x"), BatchRecord("aws::b", "y")]).job
        bedrock.finish({"aws::a": "Answer A", "aws::b": "Answer B"})

        assert batch.collect(job) == {"aws::a": "Answer A", "aws::b": "Answer B"}

    def test_padding_answers_are_thrown_away(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit(_records(2)).job
        bedrock.finish()

        assert set(batch.collect(job)) == {"aws::chunk-0", "aws::chunk-1"}

    def test_a_record_that_failed_has_none(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit(_records(3)).job
        bedrock.finish(error={"aws::chunk-1"})

        result = batch.collect(job)

        assert result["aws::chunk-1"] is None
        assert result["aws::chunk-0"] == "answer to aws::chunk-0"

    def test_a_record_missing_from_the_output_has_none(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit(_records(3)).job
        bedrock.finish(drop={"aws::chunk-2"})

        assert batch.collect(job)["aws::chunk-2"] is None

    def test_an_answer_cut_off_at_the_token_limit_has_none(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit(_records(2)).job
        bedrock.finish(stop_reason="max_tokens")

        assert batch.collect(job) == {"aws::chunk-0": None, "aws::chunk-1": None}

    def test_only_text_blocks_are_joined(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit(_records(1)).job
        out = bedrock.created[-1]["outputDataConfig"]["s3OutputDataConfig"]["s3Uri"].removeprefix(f"s3://{BUCKET}/")
        content = [
            {"type": "thinking", "thinking": "hmm"},
            {"type": "text", "text": "Title\n"},
            {"type": "text", "text": "Fact."},
        ]
        line = json.dumps({"recordId": "aws::chunk-0", "modelOutput": {"content": content, "stop_reason": "end_turn"}})
        s3.put_object(Bucket=BUCKET, Key=f"{out}job1/records.jsonl.out", Body=line.encode())

        assert batch.collect(job) == {"aws::chunk-0": "Title\nFact."}

    def test_answers_in_several_output_files_are_all_read(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit(_records(2)).job
        out = bedrock.created[-1]["outputDataConfig"]["s3OutputDataConfig"]["s3Uri"].removeprefix(f"s3://{BUCKET}/")
        for i, text in enumerate(("one", "two")):
            line = json.dumps(
                {"recordId": f"aws::chunk-{i}", "modelOutput": {"content": [{"type": "text", "text": text}]}}
            )
            s3.put_object(Bucket=BUCKET, Key=f"{out}job1/part{i}.jsonl.out", Body=line.encode())

        assert batch.collect(job) == {"aws::chunk-0": "one", "aws::chunk-1": "two"}

    def test_the_order_of_the_output_does_not_matter(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit(_records(3)).job
        bedrock.finish()
        out = bedrock.created[-1]["outputDataConfig"]["s3OutputDataConfig"]["s3Uri"].removeprefix(f"s3://{BUCKET}/")
        key = f"{out}job1/records.jsonl.out"
        lines = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode().splitlines()
        s3.put_object(Bucket=BUCKET, Key=key, Body="\n".join(reversed(lines)).encode())

        assert list(batch.collect(job)) == ["aws::chunk-0", "aws::chunk-1", "aws::chunk-2"]
        assert batch.collect(job)["aws::chunk-1"] == "answer to aws::chunk-1"

    def test_a_job_with_no_output_file_is_an_error(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit(_records(1)).job

        with pytest.raises(BatchError, match="no .jsonl.out"):
            batch.collect(job)

    def test_a_job_with_no_manifest_is_an_error(self, s3, bedrock):
        with pytest.raises(BatchError, match="no manifest"):
            _batch(s3, bedrock).collect(JobRef("arn:job", "propositions/src/nope/manifest.json"))

    def test_a_job_is_collected_by_a_new_object_that_has_only_the_ref(self, s3, bedrock):
        job = _batch(s3, bedrock).submit([BatchRecord("aws::a", "x")]).job
        bedrock.finish({"aws::a": "kept"})

        assert _batch(s3, bedrock).collect(job) == {"aws::a": "kept"}


class TestJobSize:
    def test_it_says_how_many_records_are_real_and_how_many_are_padding(self, s3, bedrock):
        batch = _batch(s3, bedrock)
        job = batch.submit(_records(3)).job

        assert batch.job_size(job) == (3, MIN_RECORDS_PER_JOB - 3)

    def test_a_job_with_no_manifest_is_an_error(self, s3, bedrock):
        with pytest.raises(BatchError, match="no manifest"):
            _batch(s3, bedrock).job_size(JobRef("arn:job", "nope/manifest.json"))
