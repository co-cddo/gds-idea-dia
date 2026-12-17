"""Embed texts with Bedrock batch inference: submit jobs, follow them, collect the vectors.

The steps are separate, so a caller can submit, go away, and collect later:

    submit_batch_embeddings(requests, ...)  -> jobs     upload the input, start the jobs
    get_job_state(job, ...)                 -> status   ask Bedrock how a job is doing
    wait_for_jobs(jobs, ...)                -> statuses wait for every job to stop running, up to a limit
    collect_batch_embeddings(job, ...)      -> results  read a finished job's output
    embed_with_batch_jobs(requests, ...)    -> results  all three, waiting in between

Bedrock rejects a job of fewer than 100 records, so every job is padded up to 100 with filler
records whose results are thrown away (`BatchJob.padding` says how many).

Each request carries a caller-chosen `token`. Bedrock never sees it: record IDs are plain numbers,
because real document keys have spaces and `#`, and AWS documents no limit on what a record ID may
hold. The job keeps the record ID to token map. Output order is not guaranteed by AWS, so results
are always matched by record ID.

Plain boto3, no graphrag_toolkit (see `dia.embeddings`). A job takes minutes to hours, so waiting
with `time.sleep` costs nothing worth making async.
"""

import json
import logging
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

# Bedrock's own minimum number of records in one batch inference job.
BEDROCK_MIN_BATCH_SIZE = 100

# Well under Bedrock's per-job limits (100,000 records, about 1GB of input), to leave margin.
DEFAULT_MAX_RECORDS_PER_JOB = 50_000
DEFAULT_MAX_BYTES_PER_JOB = 900_000_000

# Rough JSON overhead of one input record, on top of its text.
_RECORD_OVERHEAD_BYTES = 64

_PADDING_TEXT = "padding"
_PADDING_ID_PREFIX = "pad-"

_RUNNING_STATUSES = {"Submitted", "Validating", "Scheduled", "InProgress", "Stopping"}
_SUCCEEDED_STATUSES = {"Completed", "PartiallyCompleted"}
_UNKNOWN_JOB_CODE = "ResourceNotFoundException"

# How long to wait for jobs before giving the run back. Bedrock batch jobs can take up to a day.
DEFAULT_MAX_WAIT_SECONDS = 6 * 60 * 60
DEFAULT_POLL_SECONDS = 30.0


class JobState(StrEnum):
    """Where a batch job is, as far as a caller needs to know."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"  # Bedrock says Failed, Stopped or Expired
    LOST = "lost"  # Bedrock has no record of the job


class BatchEmbeddingJobError(Exception):
    """A batch job ended Failed, Stopped or Expired, or Bedrock no longer knows it. A PartiallyCompleted
    job is not an error: its good records are still returned."""


class BatchWaitTimeoutError(Exception):
    """The jobs were still running when the wait limit passed. They keep running: collect them later.

    Attributes:
        still_running: The jobs that had not finished.
    """

    def __init__(self, still_running: "list[BatchJob]", waited_seconds: float) -> None:
        super().__init__(f"{len(still_running)} batch job(s) still running after {waited_seconds:.0f} seconds")
        self.still_running = still_running


@dataclass(frozen=True)
class JobStatus:
    """What Bedrock says about a job: its state, and Bedrock's own words for why when it is not good."""

    state: JobState
    detail: str = ""


@dataclass(frozen=True)
class BatchEmbeddingRequest:
    """One text to embed. `token` is the caller's own identifier for it, unique within a call."""

    token: str
    text: str


@dataclass(frozen=True)
class BatchEmbeddingResult:
    """The embedding for the request with this `token`.

    `embedding` is None and `error` is set if this one record failed. That does not fail the job.
    """

    token: str
    embedding: list[float] | None
    error: str | None = None


@dataclass(frozen=True)
class BatchJob:
    """A submitted job, and what is needed to read its output.

    Attributes:
        job_arn: The job's ARN.
        output_prefix: Where in the bucket the job writes its output.
        record_id_to_token: The record ID of each real record, and the request token it stands for.
        padding: How many filler records were added to reach Bedrock's minimum.
    """

    job_arn: str
    output_prefix: str
    record_id_to_token: dict[str, str] = field(default_factory=dict)
    padding: int = 0


def _record_bytes(request: BatchEmbeddingRequest) -> int:
    return len(request.text.encode("utf-8")) + _RECORD_OVERHEAD_BYTES


def split_into_jobs(
    requests: Sequence[BatchEmbeddingRequest], max_records_per_job: int, max_bytes_per_job: int
) -> list[list[BatchEmbeddingRequest]]:
    """Group requests so that no group has more than `max_records_per_job` records or about
    `max_bytes_per_job` bytes of input. A group smaller than Bedrock's minimum is padded later.

    A single request over `max_bytes_per_job` gets a group of its own.
    """
    groups: list[list[BatchEmbeddingRequest]] = []
    current: list[BatchEmbeddingRequest] = []
    current_bytes = 0
    for request in requests:
        size = _record_bytes(request)
        if current and (len(current) >= max_records_per_job or current_bytes + size > max_bytes_per_job):
            groups.append(current)
            current, current_bytes = [], 0
        current.append(request)
        current_bytes += size
    if current:
        groups.append(current)
    return groups


def _input_lines(group: Sequence[BatchEmbeddingRequest]) -> tuple[list[str], dict[str, str], int]:
    """The JSONL input lines for one job, the record ID to token map, and the padding count."""
    record_id_to_token: dict[str, str] = {}
    lines: list[str] = []
    for index, request in enumerate(group):
        record_id = str(index)
        record_id_to_token[record_id] = request.token
        lines.append(json.dumps({"recordId": record_id, "modelInput": {"inputText": request.text}}))
    padding = max(0, BEDROCK_MIN_BATCH_SIZE - len(group))
    for index in range(padding):
        lines.append(
            json.dumps({"recordId": f"{_PADDING_ID_PREFIX}{index}", "modelInput": {"inputText": _PADDING_TEXT}})
        )
    return lines, record_id_to_token, padding


def _submit_job(
    group: Sequence[BatchEmbeddingRequest],
    *,
    model_id: str,
    role_arn: str,
    bucket: str,
    key_prefix: str,
    bedrock_client,
    s3_client,
) -> BatchJob:
    lines, record_id_to_token, padding = _input_lines(group)
    job_id = uuid.uuid4().hex[:12]
    input_key = f"{key_prefix}/{job_id}/input.jsonl"
    output_prefix = f"{key_prefix}/{job_id}/output/"

    s3_client.put_object(Bucket=bucket, Key=input_key, Body="\n".join(lines).encode("utf-8"))
    response = bedrock_client.create_model_invocation_job(
        jobName=f"dia-embed-{job_id}",
        roleArn=role_arn,
        modelId=model_id,
        inputDataConfig={"s3InputDataConfig": {"s3Uri": f"s3://{bucket}/{input_key}"}},
        outputDataConfig={"s3OutputDataConfig": {"s3Uri": f"s3://{bucket}/{output_prefix}"}},
    )
    logger.info(
        "submitted batch embedding job: arn=%s records=%d padding=%d input=%s",
        response["jobArn"],
        len(group),
        padding,
        input_key,
    )
    return BatchJob(
        job_arn=response["jobArn"],
        output_prefix=output_prefix,
        record_id_to_token=record_id_to_token,
        padding=padding,
    )


def submit_batch_embeddings(
    requests: Sequence[BatchEmbeddingRequest],
    *,
    model_id: str,
    role_arn: str,
    bucket: str,
    key_prefix: str,
    bedrock_client,
    s3_client,
    max_records_per_job: int = DEFAULT_MAX_RECORDS_PER_JOB,
    max_bytes_per_job: int = DEFAULT_MAX_BYTES_PER_JOB,
) -> list[BatchJob]:
    """Start the jobs that embed `requests`: one job, or several if the limits need it.

    Args:
        requests: The texts to embed. Tokens must be unique.
        model_id: The embedding model.
        role_arn: The role Bedrock runs the jobs as. It must read and write `bucket`.
        bucket: The bucket for the jobs' input and output.
        key_prefix: Where in the bucket they go: `{key_prefix}/{job id}/`.
        bedrock_client: A `bedrock` client (not `bedrock-runtime`).
        s3_client: An S3 client.
        max_records_per_job: The most real records in one job.
        max_bytes_per_job: About the most input bytes in one job.

    Returns:
        The jobs, in request order. Empty if there are no requests.

    Raises:
        ValueError: Two requests have the same token.
    """
    tokens: list[str] = [request.token for request in requests]
    if len(set(tokens)) != len(tokens):
        raise ValueError("request tokens must be unique")
    jobs: list[BatchJob] = [
        _submit_job(
            group,
            model_id=model_id,
            role_arn=role_arn,
            bucket=bucket,
            key_prefix=key_prefix,
            bedrock_client=bedrock_client,
            s3_client=s3_client,
        )
        for group in split_into_jobs(requests, max_records_per_job, max_bytes_per_job)
    ]
    if len(jobs) > 1:
        logger.info("split %d requests into %d batch jobs", len(requests), len(jobs))
    return jobs


def get_job_state(job: BatchJob, *, bedrock_client) -> JobStatus:
    """Ask Bedrock how `job` is doing.

    A job that ended Failed, Stopped or Expired is `FAILED`, and one Bedrock has no record of (it is
    only kept for a while) is `LOST`. Neither raises: what to do about it is the caller's decision.
    Any other error from Bedrock, such as no permission, is raised.
    """
    try:
        response = bedrock_client.get_model_invocation_job(jobIdentifier=job.job_arn)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == _UNKNOWN_JOB_CODE:
            return JobStatus(JobState.LOST, f"Bedrock has no job {job.job_arn}")
        raise
    status: str = response["status"]
    if status in _RUNNING_STATUSES:
        return JobStatus(JobState.RUNNING)
    if status in _SUCCEEDED_STATUSES:
        return JobStatus(JobState.SUCCEEDED)
    return JobStatus(JobState.FAILED, f"status {status}: {response.get('message', '')}".strip())


def wait_for_jobs(
    jobs: Sequence[BatchJob],
    *,
    bedrock_client,
    poll_interval_seconds: float = DEFAULT_POLL_SECONDS,
    max_wait_seconds: float = DEFAULT_MAX_WAIT_SECONDS,
) -> list[JobStatus]:
    """Wait until no job is running, polling them all together.

    Args:
        jobs: The jobs to wait for.
        bedrock_client: A `bedrock` client.
        poll_interval_seconds: Time between rounds of asking Bedrock.
        max_wait_seconds: How long to wait in total.

    Returns:
        The final status of each job, in order. None is `RUNNING`.

    Raises:
        BatchWaitTimeoutError: Some jobs were still running at the limit. They carry on running.
    """
    started: float = time.monotonic()
    statuses: dict[str, JobStatus] = {}
    while True:
        for job in jobs:
            if job.job_arn not in statuses:
                status: JobStatus = get_job_state(job, bedrock_client=bedrock_client)
                if status.state is not JobState.RUNNING:
                    statuses[job.job_arn] = status
        if len(statuses) == len(jobs):
            return [statuses[job.job_arn] for job in jobs]
        waited: float = time.monotonic() - started
        if waited + poll_interval_seconds > max_wait_seconds:
            raise BatchWaitTimeoutError([job for job in jobs if job.job_arn not in statuses], waited)
        time.sleep(poll_interval_seconds)


def collect_batch_embeddings(job: BatchJob, *, bucket: str, s3_client) -> list[BatchEmbeddingResult]:
    """Read a finished job's output.

    Padding records are dropped. A real record with no output gets an error result, so the list
    always has one result per request in the job. Order is the job's record order.
    """
    by_token: dict[str, BatchEmbeddingResult] = {}
    for page in s3_client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=job.output_prefix):
        for obj in page.get("Contents", []):
            if not obj["Key"].endswith(".jsonl.out"):  # the manifest sits beside the output
                continue
            body = s3_client.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read().decode("utf-8")
            for line in filter(str.strip, body.splitlines()):
                row = json.loads(line)
                token: str | None = job.record_id_to_token.get(row["recordId"])
                if token is None:
                    if not row["recordId"].startswith(_PADDING_ID_PREFIX):
                        logger.warning("batch output has an unknown record ID %r", row["recordId"])
                    continue
                if "error" in row:
                    by_token[token] = BatchEmbeddingResult(token, None, error=str(row["error"]))
                else:
                    by_token[token] = BatchEmbeddingResult(token, row["modelOutput"]["embedding"])
    return [
        by_token.get(token) or BatchEmbeddingResult(token, None, error="no output record for this request")
        for token in job.record_id_to_token.values()
    ]


def embed_with_batch_jobs(
    requests: Sequence[BatchEmbeddingRequest],
    *,
    model_id: str,
    role_arn: str,
    bucket: str,
    key_prefix: str,
    bedrock_client,
    s3_client,
    poll_interval_seconds: float = DEFAULT_POLL_SECONDS,
    max_wait_seconds: float = DEFAULT_MAX_WAIT_SECONDS,
    max_records_per_job: int = DEFAULT_MAX_RECORDS_PER_JOB,
    max_bytes_per_job: int = DEFAULT_MAX_BYTES_PER_JOB,
    on_submit: Callable[[list[BatchJob]], None] | None = None,
) -> list[BatchEmbeddingResult]:
    """Submit, wait for every job, and collect: one result per request, in request order.

    A record that failed has `embedding` None and an `error`; the others are still returned.
    `on_submit` is called with the jobs as soon as they are started, before waiting.

    Raises:
        ValueError: Two requests have the same token.
        BatchEmbeddingJobError: A job Failed, was Stopped or Expired, or Bedrock lost it.
        BatchWaitTimeoutError: A job was still running after `max_wait_seconds`. It carries on running.
    """
    jobs: list[BatchJob] = submit_batch_embeddings(
        requests,
        model_id=model_id,
        role_arn=role_arn,
        bucket=bucket,
        key_prefix=key_prefix,
        bedrock_client=bedrock_client,
        s3_client=s3_client,
        max_records_per_job=max_records_per_job,
        max_bytes_per_job=max_bytes_per_job,
    )
    if on_submit is not None:
        on_submit(jobs)
    statuses: list[JobStatus] = wait_for_jobs(
        jobs,
        bedrock_client=bedrock_client,
        poll_interval_seconds=poll_interval_seconds,
        max_wait_seconds=max_wait_seconds,
    )
    for job, status in zip(jobs, statuses, strict=True):
        if status.state is not JobState.SUCCEEDED:
            raise BatchEmbeddingJobError(f"batch job did not finish: arn={job.job_arn} {status.detail}")
    by_token: dict[str, BatchEmbeddingResult] = {}
    for job in jobs:
        for result in collect_batch_embeddings(job, bucket=bucket, s3_client=s3_client):
            by_token[result.token] = result
    return [by_token[request.token] for request in requests]
