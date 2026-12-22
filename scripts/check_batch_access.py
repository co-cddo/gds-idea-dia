"""Run one tiny Bedrock batch job, to prove batch works for a model in this account. Costs a few pence.

Run from a normal dev session:

    uv run python scripts/check_batch_access.py                       # submit, then print the job
    uv run python scripts/check_batch_access.py --wait                # submit and poll until it ends, then collect
    uv run python scripts/check_batch_access.py --model eu.anthropic.claude-opus-5 --wait

It sends one real request ("reply PONG") plus the 99 filler records Bedrock's minimum needs, through the same
`BedrockBatch` the pipeline will use, with the batch bucket and role from the runtime config. A job can take
anything from minutes to a day, so without `--wait` it only prints the job's ARN and how to look at it later.

It answers what the code could only assume (see docs/plans/extraction-stages.md, "To check"):

  * is the model accepted for batch, as the `eu.` profile, in eu-west-2?
  * does the service role work: can Bedrock read the input and write the output?
  * is a job's output `<output prefix>/<job id>/<input name>.jsonl.out`, as `collect` expects?
  * does Opus 5 accept `thinking: disabled` in a batch request?

It uses your own credentials, so it does not prove the pipeline task role's permissions: those are checked by the
first `--remote` batch run, or by `aws iam simulate-principal-policy` on the deployed role.
"""

from __future__ import annotations

import argparse
import time
from typing import get_args

import boto3

from dia.cli_helpers import current_names
from dia.config import ApprovedModel, ExtractionConfig
from dia.extraction.batch import BatchRecord, BatchSettings, BedrockBatch, JobRef, JobState
from dia.naming import REGION, Bucket
from dia.runtime_config import RuntimeConfig

POLL_SECONDS = 60
RECORD_ID = "check-1"
PROMPT = "Reply with the single word PONG."


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--model", default=ExtractionConfig().extraction_model, choices=get_args(ApprovedModel))
    parser.add_argument("--wait", action="store_true", help="Poll until the job ends, then collect its answer.")
    args = parser.parse_args()

    names = current_names()
    runtime = RuntimeConfig.load(names)
    config = ExtractionConfig(extraction_model=args.model, max_tokens=64)
    settings = BatchSettings(
        role_arn=runtime.batch_role_arn,
        bucket=names(Bucket.BATCH),
        key_prefix="check",
        job_name_prefix="dia-check",
    )
    s3 = boto3.client("s3", region_name=REGION)
    batch = BedrockBatch(boto3.client("bedrock", region_name=REGION), s3, config, settings)

    print(f"Model:  {config.extraction_model}\nBucket: {settings.bucket}\nRole:   {settings.role_arn}")
    submission = batch.submit([BatchRecord(RECORD_ID, PROMPT)])
    job: JobRef = submission.job
    print(f"Submitted: {job.job_arn}\n  {submission.records} real record, {submission.padding} padding")
    print(f"  manifest: s3://{settings.bucket}/{job.manifest_key}")
    if not args.wait:
        print("Not waiting. Look at it later in the Bedrock console (Batch inference), or run with --wait.")
        return 0

    while (status := batch.status(job)).state is JobState.RUNNING:
        print(f"  {status.bedrock_status} ...")
        time.sleep(POLL_SECONDS)
    print(f"Ended: {status.bedrock_status}" + (f" - {status.message}" if status.message else ""))
    if status.state is JobState.FAILED:
        return 1

    manifest_prefix = job.manifest_key.rsplit("/", 1)[0]
    print("Files the job left (the output layout `collect` relies on):")
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=settings.bucket, Prefix=manifest_prefix):
        for obj in page.get("Contents", []):
            print(f"  {obj['Key']}  ({obj['Size']} bytes)")
    answers = batch.collect(job)
    print(f"Answer for {RECORD_ID}: {answers[RECORD_ID]!r}")
    return 0 if answers[RECORD_ID] else 1


if __name__ == "__main__":
    raise SystemExit(main())
