"""Bedrock batch jobs for the extraction stages, as three calls that never wait: `submit`, `status`, `collect`.

A batch job can take more than a day, so nothing here blocks on one. A stage submits a job and records each
document as submitted with the job's ARN; a later run asks for the job's `status` and, when it is finished,
`collect`s the answers.

    batch = BedrockBatch(bedrock, s3, config, settings)
    submission = batch.submit([BatchRecord("chunk-1", "Summarise: ..."), ...])   # pads to 100, uploads, starts the job
    ...                                                                            # a later run
    if batch.status(submission.job).state is JobState.FINISHED:
        answers = batch.collect(submission.job)       # {"chunk-1": "Summary ...", "chunk-2": None}

The toolkit's own batch extractors cannot be used for this: they do upload, job, wait and download in one
blocking call, never return the job's ID, ignore the model they were given below 100 records, and build requests
that need a temperature, which Opus 5 does not take. Only the Anthropic Messages request format is built here,
which is what Sonnet 4.6 and Opus 5 use.

Not checked here, because nothing in the account has run a real job yet: Bedrock's quotas on records and bytes
per job (a job over them is refused by Bedrock at submit), and the exact layout of a job's output files.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from dia.config import MODELS_THINKING_BY_DEFAULT, ExtractionConfig

logger = logging.getLogger(__name__)

MIN_RECORDS_PER_JOB = 100
"""Bedrock refuses a job with fewer records (the quota "Minimum number of records per batch inference job"),
so a smaller job is padded up to this with filler records. The toolkit uses the same figure."""

PADDING_PREFIX = "padding-"
"""The start of every filler record's ID. A real record's ID must not start with it."""

_PADDING_PROMPT = "Reply with the single word OK."
_PADDING_MAX_TOKENS = 16

_ANTHROPIC_VERSION = "bedrock-2023-05-31"
_OUTPUT_SUFFIX = ".jsonl.out"


class BatchError(Exception):
    """A batch job's files are not as expected: no output, or a manifest that cannot be read."""


@dataclass(frozen=True)
class BatchRecord:
    """One request in a job: an ID the answer comes back under, and the whole prompt to send.

    Attributes:
        record_id: Identifies the request. Unique within the job, and must not start with `PADDING_PREFIX`.
        prompt: The complete text of the user message.
    """

    record_id: str
    prompt: str


@dataclass(frozen=True)
class BatchSettings:
    """Where a job's files go and who runs it.

    Attributes:
        role_arn: The role Bedrock assumes to read the input and write the output (the batch service role).
        bucket: The bucket for the job's input, manifest and output.
        key_prefix: Where in the bucket, without a trailing slash. Each job gets its own folder under it.
        job_name_prefix: The start of each job's name, which Bedrock shows in its console.
        timeout_hours: How long Bedrock may take before it expires the job. Bedrock accepts 24 to 168.
    """

    role_arn: str
    bucket: str
    key_prefix: str
    job_name_prefix: str
    timeout_hours: int = 24

    def __post_init__(self) -> None:
        if not 24 <= self.timeout_hours <= 168:
            raise ValueError("timeout_hours must be between 24 and 168")
        if self.key_prefix.endswith("/"):
            raise ValueError("key_prefix must not end with a slash")


@dataclass(frozen=True)
class JobRef:
    """A submitted job, as a stage records it in the ledger.

    Attributes:
        job_arn: Bedrock's ID for the job.
        manifest_key: The key, in the settings' bucket, of the job's manifest.
    """

    job_arn: str
    manifest_key: str


@dataclass(frozen=True)
class Submission:
    """What `submit` did.

    Attributes:
        job: The job, to record.
        records: Real records sent.
        padding: Filler records added to reach `MIN_RECORDS_PER_JOB`. Their answers are thrown away.
    """

    job: JobRef
    records: int
    padding: int


class JobState(StrEnum):
    """Where a job is, as far as a stage needs to know."""

    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"


@dataclass(frozen=True)
class JobStatus:
    """A job's state, and Bedrock's message about it, which says why a job failed.

    Attributes:
        state: `RUNNING` (leave it), `FINISHED` (collect it; a partly completed job is finished, and its failed
            records collect as None) or `FAILED` (failed, stopped or expired: there is nothing to collect).
        message: Bedrock's message, if it gave one.
        bedrock_status: Bedrock's own word for the state, for logs.
    """

    state: JobState
    message: str | None
    bedrock_status: str


_STATES: dict[str, JobState] = {
    "Submitted": JobState.RUNNING,
    "Validating": JobState.RUNNING,
    "Scheduled": JobState.RUNNING,
    "InProgress": JobState.RUNNING,
    "Stopping": JobState.RUNNING,
    "Completed": JobState.FINISHED,
    "PartiallyCompleted": JobState.FINISHED,
    "Failed": JobState.FAILED,
    "Stopped": JobState.FAILED,
    "Expired": JobState.FAILED,
}


def _padding_ids(count: int) -> Iterator[str]:
    return (f"{PADDING_PREFIX}{i:06d}" for i in range(count))


class BedrockBatch:
    """Submits, checks and collects Bedrock batch jobs for one extraction model.

    Args:
        bedrock: A `bedrock` (control plane) client.
        s3: An S3 client that can write to and read from the settings' bucket.
        config: The extraction settings: the model, its max tokens, and a temperature for a model that takes one.
        settings: Where the files go and who runs the job.
    """

    def __init__(self, bedrock: Any, s3: Any, config: ExtractionConfig, settings: BatchSettings) -> None:
        self._bedrock = bedrock
        self._s3 = s3
        self._config = config
        self._settings = settings
        self._temperature: float | None = config.request_temperature()

    def submit(self, records: Sequence[BatchRecord]) -> Submission:
        """Upload the records and start one job for them, without waiting for it.

        A job of fewer than `MIN_RECORDS_PER_JOB` records is padded with filler records. The job's input and a
        manifest (which says which records are real) are written before the job is created, so a job that was
        accepted always has its manifest. If creating the job fails, those files are left behind and expire with
        the bucket's lifecycle rule.

        Raises:
            ValueError: No records, an empty or repeated record ID, or one that starts with `PADDING_PREFIX`.
            botocore.exceptions.ClientError: S3 or Bedrock refused a call, for example a job over a Bedrock quota.
        """
        self._check(records)
        padding: int = max(0, MIN_RECORDS_PER_JOB - len(records))

        token: str = uuid.uuid4().hex
        job_name: str = f"{self._settings.job_name_prefix}-{token[:12]}"
        folder: str = f"{self._settings.key_prefix}/{job_name}"
        input_key, output_prefix, manifest_key = (
            f"{folder}/input/records.jsonl",
            f"{folder}/output/",
            f"{folder}/manifest.json",
        )

        lines: list[str] = [
            json.dumps({"recordId": r.record_id, "modelInput": self._request(r.prompt, self._config.max_tokens)})
            for r in records
        ]
        lines += [
            json.dumps({"recordId": record_id, "modelInput": self._request(_PADDING_PROMPT, _PADDING_MAX_TOKENS)})
            for record_id in _padding_ids(padding)
        ]
        manifest = {
            "job_name": job_name,
            "model": self._config.extraction_model,
            "submitted_at": datetime.now(tz=UTC).isoformat(),
            "input_key": input_key,
            "output_prefix": output_prefix,
            "record_ids": [r.record_id for r in records],
            "padding": padding,
        }
        bucket: str = self._settings.bucket
        self._s3.put_object(Bucket=bucket, Key=input_key, Body="\n".join(lines).encode())
        self._s3.put_object(Bucket=bucket, Key=manifest_key, Body=json.dumps(manifest).encode())

        response = self._bedrock.create_model_invocation_job(
            jobName=job_name,
            roleArn=self._settings.role_arn,
            modelId=self._config.extraction_model,
            inputDataConfig={"s3InputDataConfig": {"s3Uri": f"s3://{bucket}/{input_key}"}},
            outputDataConfig={"s3OutputDataConfig": {"s3Uri": f"s3://{bucket}/{output_prefix}"}},
            timeoutDurationInHours=self._settings.timeout_hours,
            clientRequestToken=str(uuid.UUID(token)),
        )
        logger.info("submitted batch job %s: %d records and %d padding", job_name, len(records), padding)
        return Submission(JobRef(response["jobArn"], manifest_key), len(records), padding)

    def status(self, job: JobRef) -> JobStatus:
        """Ask Bedrock where the job is.

        Raises:
            botocore.exceptions.ClientError: Bedrock refused the call, for example for a job it does not know.
            BatchError: Bedrock reported a status this code does not know. It is not guessed at.
        """
        response = self._bedrock.get_model_invocation_job(jobIdentifier=job.job_arn)
        bedrock_status: str = response["status"]
        try:
            state: JobState = _STATES[bedrock_status]
        except KeyError:
            raise BatchError(f"job {job.job_arn} has a status this code does not know: {bedrock_status}") from None
        return JobStatus(state, response.get("message"), bedrock_status)

    def collect(self, job: JobRef) -> dict[str, str | None]:
        """Read a finished job's answers, one per real record.

        Padding records are left out. A record has None for its answer if it failed, if the model's answer was cut
        off at the token limit (a cut-off answer would parse as a shorter, wrong one), or if the job's output has no
        line for it. Call this only for a job whose `status` is `FINISHED`.

        Raises:
            BatchError: The manifest cannot be read, or the job has no output file.
            botocore.exceptions.ClientError: S3 refused a call.
        """
        manifest: dict[str, Any] = self._read_manifest(job)
        found: dict[str, str | None] = {}
        for line in self._output_lines(manifest["output_prefix"]):
            record: dict[str, Any] = json.loads(line)
            found[record["recordId"]] = self._answer(record)
        return {record_id: found.get(record_id) for record_id in manifest["record_ids"]}

    def job_size(self, job: JobRef) -> tuple[int, int]:
        """How many real records the job holds and how many filler records were added to it, from its manifest.

        Raises:
            BatchError: The manifest cannot be read.
        """
        manifest: dict[str, Any] = self._read_manifest(job)
        return len(manifest["record_ids"]), manifest["padding"]

    def _check(self, records: Sequence[BatchRecord]) -> None:
        if not records:
            raise ValueError("a job needs at least one record")
        ids: list[str] = [r.record_id for r in records]
        if not all(ids):
            raise ValueError("every record needs an ID")
        if len(set(ids)) != len(ids):
            raise ValueError("record IDs must be unique")
        if any(i.startswith(PADDING_PREFIX) for i in ids):
            raise ValueError(f"a record ID must not start with {PADDING_PREFIX!r}")

    def _request(self, prompt: str, max_tokens: int) -> dict[str, Any]:
        """A request body in the Anthropic Messages format, as `InvokeModel` takes it."""
        body: dict[str, Any] = {
            "anthropic_version": _ANTHROPIC_VERSION,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
        }
        if self._temperature is not None:
            body["temperature"] = self._temperature
        if self._config.extraction_model in MODELS_THINKING_BY_DEFAULT:
            body["thinking"] = {"type": "disabled"}
        return body

    def _read_manifest(self, job: JobRef) -> dict[str, Any]:
        try:
            body = self._s3.get_object(Bucket=self._settings.bucket, Key=job.manifest_key)["Body"].read()
            return json.loads(body)
        except self._s3.exceptions.NoSuchKey as error:
            raise BatchError(f"no manifest at {job.manifest_key}") from error

    def _output_lines(self, output_prefix: str) -> Iterator[str]:
        bucket: str = self._settings.bucket
        keys: list[str] = []
        for page in self._s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=output_prefix):
            keys += [obj["Key"] for obj in page.get("Contents", []) if obj["Key"].endswith(_OUTPUT_SUFFIX)]
        if not keys:
            raise BatchError(f"no {_OUTPUT_SUFFIX} file under s3://{bucket}/{output_prefix}")
        for key in sorted(keys):
            for raw in self._s3.get_object(Bucket=bucket, Key=key)["Body"].iter_lines():
                if raw.strip():
                    yield raw.decode()

    @staticmethod
    def _answer(record: dict[str, Any]) -> str | None:
        """The text of one output line, or None for a record that failed or was cut off."""
        output: dict[str, Any] | None = record.get("modelOutput")
        if record.get("error") or not output:
            return None
        if output.get("stop_reason") == "max_tokens":
            return None
        return "".join(block.get("text", "") for block in output.get("content", []) if block.get("type") == "text")
