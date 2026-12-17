"""Tests for dia.embeddings.bedrock_batch_client."""

import json

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from dia.embeddings.bedrock_batch_client import (
    BEDROCK_MIN_BATCH_SIZE,
    BatchEmbeddingJobError,
    BatchEmbeddingRequest,
    BatchWaitTimeoutError,
    JobState,
    collect_batch_embeddings,
    embed_with_batch_jobs,
    get_job_state,
    split_into_jobs,
    submit_batch_embeddings,
    wait_for_jobs,
)

BUCKET = "test-batch-embeddings-bucket"
ROLE_ARN = "arn:aws:iam::123456789012:role/batch-embedding-role"
MODEL_ID = "amazon.titan-embed-text-v2:0"
PREFIX = "chunking/gats"


def _requests(count: int, text: str = "hello") -> list[BatchEmbeddingRequest]:
    return [BatchEmbeddingRequest(token=f"t{i}", text=f"{text} {i}") for i in range(count)]


@pytest.fixture
def s3_client():
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        yield client


class FakeBedrock:
    """Records created jobs, and answers status calls from a script (default: Completed)."""

    def __init__(self) -> None:
        self.created: list[dict] = []
        self.statuses: dict[str, list[str]] = {}
        self.messages: dict[str, str] = {}
        self.errors: dict[str, Exception] = {}
        self.polls = 0

    def create_model_invocation_job(self, **kwargs) -> dict:
        arn = f"arn:aws:bedrock:eu-west-2:123456789012:model-invocation-job/job-{len(self.created) + 1}"
        self.created.append({**kwargs, "jobArn": arn})
        return {"jobArn": arn}

    def get_model_invocation_job(self, jobIdentifier: str) -> dict:  # noqa: N803 - boto3's kwarg name
        self.polls += 1
        if jobIdentifier in self.errors:
            raise self.errors[jobIdentifier]
        script = self.statuses.get(jobIdentifier, ["Completed"])
        status = script.pop(0) if len(script) > 1 else script[0]
        return {"status": status, "message": self.messages.get(jobIdentifier, "")}


def _submit(bedrock, s3_client, requests, **options):
    return submit_batch_embeddings(
        requests,
        model_id=MODEL_ID,
        role_arn=ROLE_ARN,
        bucket=BUCKET,
        key_prefix=PREFIX,
        bedrock_client=bedrock,
        s3_client=s3_client,
        **options,
    )


def _input_rows(s3_client, bedrock, index=0) -> list[dict]:
    uri = bedrock.created[index]["inputDataConfig"]["s3InputDataConfig"]["s3Uri"]
    key = uri.removeprefix(f"s3://{BUCKET}/")
    body = s3_client.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode()
    return [json.loads(line) for line in body.splitlines()]


def _write_output(s3_client, job, vectors: dict[str, list[float]], *, errors=(), padding=True, extra=()):
    """Write what Bedrock would: a .jsonl.out file (in scrambled order) and a manifest beside it."""
    rows = [
        {"recordId": rid, "modelOutput": {"embedding": vectors[tok]}} for rid, tok in job.record_id_to_token.items()
    ]
    rows = [r for r in rows if r["recordId"] not in errors]
    rows += [{"recordId": rid, "error": {"errorMessage": "bad input"}} for rid in errors]
    rows += list(extra)
    if padding:
        rows += [{"recordId": f"pad-{i}", "modelOutput": {"embedding": [9.0]}} for i in range(job.padding)]
    body = "\n".join(json.dumps(r) for r in reversed(rows))
    s3_client.put_object(Bucket=BUCKET, Key=f"{job.output_prefix}input.jsonl.out", Body=body.encode())
    s3_client.put_object(Bucket=BUCKET, Key=f"{job.output_prefix}manifest.json.out", Body=b'{"totalRecordCount": 1}')


class TestSplitIntoJobs:
    def test_one_group_when_under_the_limits(self):
        groups = split_into_jobs(_requests(10), max_records_per_job=100, max_bytes_per_job=1_000_000)

        assert [len(g) for g in groups] == [10]

    def test_splits_by_record_count(self):
        groups = split_into_jobs(_requests(7), max_records_per_job=3, max_bytes_per_job=1_000_000)

        assert [len(g) for g in groups] == [3, 3, 1]

    def test_splits_by_byte_size(self):
        groups = split_into_jobs(_requests(5, "x" * 100), max_records_per_job=100, max_bytes_per_job=200)

        assert [len(g) for g in groups] == [1] * 5

    def test_a_request_over_the_byte_limit_gets_its_own_group(self):
        groups = split_into_jobs(_requests(1, "x" * 500), max_records_per_job=100, max_bytes_per_job=200)

        assert [len(g) for g in groups] == [1]

    def test_no_requests_no_groups(self):
        assert split_into_jobs([], max_records_per_job=100, max_bytes_per_job=1_000_000) == []


class TestSubmit:
    def test_a_small_job_is_padded_to_the_bedrock_minimum(self, s3_client):
        bedrock = FakeBedrock()

        (job,) = _submit(bedrock, s3_client, _requests(30))

        rows = _input_rows(s3_client, bedrock)
        assert len(rows) == BEDROCK_MIN_BATCH_SIZE
        assert job.padding == 70
        assert len(job.record_id_to_token) == 30
        assert sum(r["recordId"].startswith("pad-") for r in rows) == 70

    def test_a_job_at_the_minimum_has_no_padding(self, s3_client):
        bedrock = FakeBedrock()

        (job,) = _submit(bedrock, s3_client, _requests(BEDROCK_MIN_BATCH_SIZE))

        assert job.padding == 0
        assert len(_input_rows(s3_client, bedrock)) == BEDROCK_MIN_BATCH_SIZE

    def test_each_job_is_padded_on_its_own_when_the_limits_split_the_requests(self, s3_client):
        bedrock = FakeBedrock()

        jobs = _submit(bedrock, s3_client, _requests(130), max_records_per_job=120)

        assert [len(j.record_id_to_token) for j in jobs] == [120, 10]
        assert [j.padding for j in jobs] == [0, 90]
        assert all(len(_input_rows(s3_client, bedrock, i)) >= BEDROCK_MIN_BATCH_SIZE for i in range(2))

    def test_record_ids_are_plain_numbers_and_the_text_is_sent(self, s3_client):
        bedrock = FakeBedrock()
        requests = [BatchEmbeddingRequest(token="files/HMRC case #1.pdf:0", text="The programme will cost £4m.")]

        (job,) = _submit(bedrock, s3_client, requests)

        real = [r for r in _input_rows(s3_client, bedrock) if not r["recordId"].startswith("pad-")]
        assert real == [{"recordId": "0", "modelInput": {"inputText": "The programme will cost £4m."}}]
        assert job.record_id_to_token == {"0": "files/HMRC case #1.pdf:0"}

    def test_the_job_is_created_with_the_model_the_role_and_the_bucket_paths(self, s3_client):
        bedrock = FakeBedrock()

        (job,) = _submit(bedrock, s3_client, _requests(3))

        (created,) = bedrock.created
        assert created["modelId"] == MODEL_ID
        assert created["roleArn"] == ROLE_ARN
        assert created["inputDataConfig"]["s3InputDataConfig"]["s3Uri"].startswith(f"s3://{BUCKET}/{PREFIX}/")
        assert created["outputDataConfig"]["s3OutputDataConfig"]["s3Uri"] == f"s3://{BUCKET}/{job.output_prefix}"
        assert job.job_arn == created["jobArn"]

    def test_no_requests_start_no_jobs(self, s3_client):
        bedrock = FakeBedrock()

        assert _submit(bedrock, s3_client, []) == []
        assert bedrock.created == []

    def test_duplicate_tokens_are_refused_before_anything_is_uploaded(self, s3_client):
        bedrock = FakeBedrock()
        requests = [BatchEmbeddingRequest("same", "a"), BatchEmbeddingRequest("same", "b")]

        with pytest.raises(ValueError, match="unique"):
            _submit(bedrock, s3_client, requests)

        assert bedrock.created == []
        assert "Contents" not in s3_client.list_objects_v2(Bucket=BUCKET)


class TestGetJobState:
    @pytest.fixture
    def job(self, s3_client):
        bedrock = FakeBedrock()
        (job,) = _submit(bedrock, s3_client, _requests(3))
        return bedrock, job

    @pytest.mark.parametrize("status", ["Submitted", "Validating", "Scheduled", "InProgress", "Stopping"])
    def test_running(self, job, status):
        bedrock, batch_job = job
        bedrock.statuses[batch_job.job_arn] = [status]

        assert get_job_state(batch_job, bedrock_client=bedrock).state is JobState.RUNNING

    @pytest.mark.parametrize("status", ["Completed", "PartiallyCompleted"])
    def test_succeeded(self, job, status):
        bedrock, batch_job = job
        bedrock.statuses[batch_job.job_arn] = [status]

        assert get_job_state(batch_job, bedrock_client=bedrock).state is JobState.SUCCEEDED

    @pytest.mark.parametrize("status", ["Failed", "Stopped", "Expired"])
    def test_a_job_that_ended_badly_is_failed_with_bedrocks_message_and_does_not_raise(self, job, status):
        bedrock, batch_job = job
        bedrock.statuses[batch_job.job_arn] = [status]
        bedrock.messages[batch_job.job_arn] = "model not available"

        result = get_job_state(batch_job, bedrock_client=bedrock)

        assert result.state is JobState.FAILED
        assert status in result.detail and "model not available" in result.detail

    def test_a_job_bedrock_no_longer_knows_is_lost(self, job):
        bedrock, batch_job = job
        bedrock.errors[batch_job.job_arn] = ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetJob")

        result = get_job_state(batch_job, bedrock_client=bedrock)

        assert result.state is JobState.LOST
        assert batch_job.job_arn in result.detail

    def test_any_other_error_is_raised(self, job):
        bedrock, batch_job = job
        bedrock.errors[batch_job.job_arn] = ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetJob")

        with pytest.raises(ClientError):
            get_job_state(batch_job, bedrock_client=bedrock)


class TestWaitForJobs:
    @pytest.fixture
    def clock(self, monkeypatch):
        """A fake clock: sleeping moves time on, and nothing really waits."""
        now = [0.0]
        monkeypatch.setattr("dia.embeddings.bedrock_batch_client.time.monotonic", lambda: now[0])
        monkeypatch.setattr(
            "dia.embeddings.bedrock_batch_client.time.sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)
        )
        return now

    def _two_jobs(self, s3_client):
        bedrock = FakeBedrock()
        return bedrock, _submit(bedrock, s3_client, _requests(130), max_records_per_job=120)

    def test_returns_each_jobs_final_status_in_order(self, s3_client, clock):
        bedrock, (first, second) = self._two_jobs(s3_client)
        bedrock.statuses[first.job_arn] = ["InProgress", "InProgress", "Completed"]
        bedrock.statuses[second.job_arn] = ["Failed"]

        statuses = wait_for_jobs([first, second], bedrock_client=bedrock, poll_interval_seconds=10)

        assert [s.state for s in statuses] == [JobState.SUCCEEDED, JobState.FAILED]
        assert clock[0] == 20

    def test_a_job_that_has_finished_is_not_asked_about_again(self, s3_client, clock):
        bedrock, (first, second) = self._two_jobs(s3_client)
        bedrock.statuses[second.job_arn] = ["InProgress", "InProgress", "InProgress", "Completed"]

        wait_for_jobs([first, second], bedrock_client=bedrock, poll_interval_seconds=10)

        assert bedrock.polls == 1 + 4

    def test_stops_waiting_at_the_limit_and_names_the_jobs_still_running(self, s3_client, clock):
        bedrock, (first, second) = self._two_jobs(s3_client)
        bedrock.statuses[second.job_arn] = ["InProgress"]

        with pytest.raises(BatchWaitTimeoutError) as raised:
            wait_for_jobs([first, second], bedrock_client=bedrock, poll_interval_seconds=60, max_wait_seconds=300)

        assert raised.value.still_running == [second]
        assert clock[0] <= 300

    def test_a_lost_job_ends_the_wait_for_it(self, s3_client, clock):
        bedrock, (first, _second) = self._two_jobs(s3_client)
        bedrock.errors[first.job_arn] = ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetJob")

        statuses = wait_for_jobs([first], bedrock_client=bedrock, poll_interval_seconds=10)

        assert statuses[0].state is JobState.LOST

    def test_no_jobs_return_at_once(self, clock):
        assert wait_for_jobs([], bedrock_client=FakeBedrock()) == []


class TestCollect:
    def test_results_are_matched_by_record_id_not_by_position(self, s3_client):
        bedrock = FakeBedrock()
        requests = _requests(5)
        (job,) = _submit(bedrock, s3_client, requests)
        vectors = {r.token: [float(i)] for i, r in enumerate(requests)}
        _write_output(s3_client, job, vectors)  # written in reverse order

        results = collect_batch_embeddings(job, bucket=BUCKET, s3_client=s3_client)

        assert [(r.token, r.embedding) for r in results] == [(r.token, vectors[r.token]) for r in requests]

    def test_padding_results_are_dropped(self, s3_client):
        bedrock = FakeBedrock()
        (job,) = _submit(bedrock, s3_client, _requests(2))
        _write_output(s3_client, job, {"t0": [1.0], "t1": [2.0]})

        results = collect_batch_embeddings(job, bucket=BUCKET, s3_client=s3_client)

        assert [r.token for r in results] == ["t0", "t1"]

    def test_a_failed_record_has_an_error_and_the_others_are_kept(self, s3_client):
        bedrock = FakeBedrock()
        (job,) = _submit(bedrock, s3_client, _requests(3))
        _write_output(s3_client, job, {"t0": [1.0], "t1": [2.0], "t2": [3.0]}, errors={"1"})

        by_token = {r.token: r for r in collect_batch_embeddings(job, bucket=BUCKET, s3_client=s3_client)}

        assert by_token["t1"].embedding is None and "bad input" in by_token["t1"].error
        assert by_token["t0"].embedding == [1.0] and by_token["t2"].embedding == [3.0]

    def test_a_record_with_no_output_gets_an_error_result(self, s3_client):
        bedrock = FakeBedrock()
        (job,) = _submit(bedrock, s3_client, _requests(2))
        _write_output(s3_client, job, {"t0": [1.0], "t1": [2.0]}, errors=set())
        output = s3_client.get_object(Bucket=BUCKET, Key=f"{job.output_prefix}input.jsonl.out")["Body"].read().decode()
        kept = [line for line in output.splitlines() if '"recordId": "1"' not in line]
        s3_client.put_object(Bucket=BUCKET, Key=f"{job.output_prefix}input.jsonl.out", Body="\n".join(kept).encode())

        by_token = {r.token: r for r in collect_batch_embeddings(job, bucket=BUCKET, s3_client=s3_client)}

        assert by_token["t1"].error == "no output record for this request"
        assert by_token["t0"].embedding == [1.0]

    def test_an_unknown_record_id_is_skipped_with_a_warning(self, s3_client, caplog):
        bedrock = FakeBedrock()
        (job,) = _submit(bedrock, s3_client, _requests(1))
        extra = [{"recordId": "999", "modelOutput": {"embedding": [5.0]}}]
        _write_output(s3_client, job, {"t0": [1.0]}, extra=extra)

        with caplog.at_level("WARNING"):
            results = collect_batch_embeddings(job, bucket=BUCKET, s3_client=s3_client)

        assert [r.token for r in results] == ["t0"]
        assert "unknown record ID" in caplog.text


class TestEmbedWithBatchJobs:
    def test_waits_for_the_job_then_returns_results_in_request_order(self, s3_client, monkeypatch):
        slept: list[float] = []
        monkeypatch.setattr("dia.embeddings.bedrock_batch_client.time.sleep", slept.append)
        bedrock = FakeBedrock()
        requests = _requests(4)
        vectors = {r.token: [float(i)] for i, r in enumerate(requests)}
        original = bedrock.create_model_invocation_job

        def create_and_prepare(**kwargs):
            response = original(**kwargs)
            bedrock.statuses[response["jobArn"]] = ["InProgress", "InProgress", "Completed"]
            return response

        bedrock.create_model_invocation_job = create_and_prepare
        real_submit = submit_batch_embeddings

        def submit_then_write(*args, **kwargs):
            jobs = real_submit(*args, **kwargs)
            for job in jobs:
                _write_output(s3_client, job, vectors)
            return jobs

        monkeypatch.setattr("dia.embeddings.bedrock_batch_client.submit_batch_embeddings", submit_then_write)

        results = embed_with_batch_jobs(
            requests,
            model_id=MODEL_ID,
            role_arn=ROLE_ARN,
            bucket=BUCKET,
            key_prefix=PREFIX,
            bedrock_client=bedrock,
            s3_client=s3_client,
            poll_interval_seconds=7,
        )

        assert [r.embedding for r in results] == [[0.0], [1.0], [2.0], [3.0]]
        assert slept == [7, 7]

    def test_a_lost_job_raises(self, s3_client, monkeypatch):
        monkeypatch.setattr("dia.embeddings.bedrock_batch_client.time.sleep", lambda _: None)
        bedrock = FakeBedrock()
        original = bedrock.create_model_invocation_job

        def create_then_lose(**kwargs):
            response = original(**kwargs)
            bedrock.errors[response["jobArn"]] = ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetJob")
            return response

        bedrock.create_model_invocation_job = create_then_lose

        with pytest.raises(BatchEmbeddingJobError, match="did not finish"):
            embed_with_batch_jobs(
                _requests(2), model_id=MODEL_ID, role_arn=ROLE_ARN, bucket=BUCKET, key_prefix=PREFIX,
                bedrock_client=bedrock, s3_client=s3_client,
            )  # fmt: skip

    def test_a_job_still_running_at_the_limit_raises_a_timeout_and_is_left_running(self, s3_client, monkeypatch):
        monkeypatch.setattr("dia.embeddings.bedrock_batch_client.time.sleep", lambda _: None)
        bedrock = FakeBedrock()
        original = bedrock.create_model_invocation_job

        def create_running(**kwargs):
            response = original(**kwargs)
            bedrock.statuses[response["jobArn"]] = ["InProgress"]
            return response

        bedrock.create_model_invocation_job = create_running

        with pytest.raises(BatchWaitTimeoutError) as raised:
            embed_with_batch_jobs(
                _requests(2), model_id=MODEL_ID, role_arn=ROLE_ARN, bucket=BUCKET, key_prefix=PREFIX,
                bedrock_client=bedrock, s3_client=s3_client, poll_interval_seconds=30, max_wait_seconds=0,
            )  # fmt: skip

        assert len(raised.value.still_running) == 1

    def test_a_failed_job_raises(self, s3_client, monkeypatch):
        monkeypatch.setattr("dia.embeddings.bedrock_batch_client.time.sleep", lambda _: None)
        bedrock = FakeBedrock()
        original = bedrock.create_model_invocation_job

        def create_failing(**kwargs):
            response = original(**kwargs)
            bedrock.statuses[response["jobArn"]] = ["Failed"]
            return response

        bedrock.create_model_invocation_job = create_failing

        with pytest.raises(BatchEmbeddingJobError):
            embed_with_batch_jobs(
                _requests(2),
                model_id=MODEL_ID,
                role_arn=ROLE_ARN,
                bucket=BUCKET,
                key_prefix=PREFIX,
                bedrock_client=bedrock,
                s3_client=s3_client,
            )

    def test_no_requests_return_nothing_and_start_no_jobs(self, s3_client):
        bedrock = FakeBedrock()

        results = embed_with_batch_jobs(
            [], model_id=MODEL_ID, role_arn=ROLE_ARN, bucket=BUCKET, key_prefix=PREFIX,
            bedrock_client=bedrock, s3_client=s3_client,
        )  # fmt: skip

        assert results == [] and bedrock.created == []
