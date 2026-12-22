"""The remote shape of a model stage: collect the answers of earlier batch jobs, submit a new job, and exit.

A batch job can take more than a day, so a run never waits for one. For one source and stage a run does two
things, in this order, and running it again later does them again:

1. **Collect.** For each job the ledger has documents `submitted` to, ask Bedrock where the job is.
   - Finished: read its answers. A document whose chunks all have an answer is written, and only then
     recorded done. A document with a chunk that has none is recorded failed, with the reason.
   - Failed, stopped or expired: delete the job's submitted records, so those documents are pending again.
   - Still running: leave it.
2. **Submit.** Take the documents still pending (the previous stage's done records, newest first, less this
   stage's done, failed and submitted ones), put one request per chunk into one job, and record each document
   as submitted with the job. Then stop.

The same rule as every stage holds: a document is recorded done only after its output is written, so a run
that stops leaves it submitted and the next run collects it again. If a run stops between Bedrock accepting a
job and the ledger recording it, those documents are submitted again next time and the first job is paid for
twice. That is accepted.

A document whose upstream output changed after it was submitted (a different version) is dropped from its job's
results and is pending again. The output's fingerprint is the one of the run that collects, so do not change the
model or the prompt while jobs are outstanding.

The prompts and the reading of answers belong to the stage (`BatchStageSpec`), and are the same ones the
on-demand path uses.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from llama_index.core.schema import TextNode

from dia.extraction.batch import BatchRecord, JobRef, JobState, JobStatus, Submission
from dia.pipeline.output_reader import OutputMissingError
from dia.pipeline.run_options import RunOptions
from dia.pipeline_ledger import LedgerRecord, PipelineLedger, Stage, Status, latest_done_records, pending
from dia.sources.gats_sidecars import name_key
from dia.writers import OutputWriter

logger = logging.getLogger(__name__)

BATCH_TIMEOUT_HOURS = 168
"""How long Bedrock may take before it expires a job: the longest it allows. Expiry loses the job's answers, and a
long wait costs nothing, so the limit is only there to stop a job that never ends."""


class UpstreamOutput(Protocol):
    """What a stage reads from the stage before it: one file per document, holding its chunks."""

    key: str
    version: str
    chunks: list[dict]


class BatchService(Protocol):
    """What this module needs of `dia.extraction.batch.BedrockBatch`."""

    def submit(self, records: Sequence[BatchRecord]) -> Submission: ...

    def status(self, job: JobRef) -> JobStatus: ...

    def collect(self, job: JobRef) -> dict[str, str | None]: ...


@dataclass(frozen=True)
class BatchStageSpec:
    """What differs between the propositions and topics stages.

    Attributes:
        stage: This stage, whose ledger records and outputs these are.
        read_upstream: Reads the previous stage's output from its ledger `output_location`. Raises
            `OutputMissingError` when nothing is there.
        render: The complete prompt for one chunk.
        parse: Turns a model's answer into what the stage keeps on the chunk's metadata.
        count: How many things a parsed answer holds. A document with none at all fails.
        metadata_key: Where the parsed answer is kept on each chunk.
        nothing_reason: The failure reason for a document with nothing at all, such as "no propositions".
        make_output: The output file's content, given `key`, `source_name`, `version`, `fingerprint`,
            `code_version` and `chunks` (the chunks as dicts) as keywords.
    """

    stage: Stage
    read_upstream: Callable[[str], UpstreamOutput]
    render: Callable[[TextNode], str]
    parse: Callable[[str], Any]
    count: Callable[[Any], int]
    metadata_key: str
    nothing_reason: str
    make_output: Callable[..., dict[str, Any]]


@dataclass
class BatchRunSummary:
    """What a run did.

    Attributes:
        upstream_done: Documents the previous stage has done.
        no_upstream_output: Of those, ones with no output location. Not recorded.
        other_department: Pending documents read and left out because they are not of the chosen departments.
        already_done: Documents this stage had done or failed at their current version, or has submitted.
        upstream_missing: Documents whose upstream output is missing or at another version. Not recorded.
        jobs_running: Jobs still running, left alone.
        waiting: Documents in those jobs.
        jobs_finished: Jobs collected.
        jobs_failed: Jobs that failed, were stopped or expired: (job ARN, Bedrock's status, its message). Their
            documents are pending again.
        collected: Documents written and recorded done from a finished job.
        stale: Documents whose upstream output changed after they were submitted. Pending again.
        failed: Documents recorded as failed, with the reason.
        attempted: Documents put into a new job, or failed before it.
        submitted: Documents recorded as submitted.
        records: Requests in the new job (one per chunk), not counting padding.
        padding: Filler requests added to reach Bedrock's minimum.
        job: The new job's ARN, if one was submitted.
    """

    upstream_done: int = 0
    no_upstream_output: int = 0
    other_department: int = 0
    already_done: int = 0
    upstream_missing: list[str] = field(default_factory=list)
    jobs_running: int = 0
    waiting: int = 0
    jobs_finished: int = 0
    jobs_failed: list[tuple[str, str, str | None]] = field(default_factory=list)
    collected: int = 0
    stale: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    attempted: int = 0
    submitted: int = 0
    records: int = 0
    padding: int = 0
    job: str | None = None


@dataclass(frozen=True)
class _Run:
    """What one run is working with, so the steps do not each take a dozen arguments."""

    spec: BatchStageSpec
    source: str
    ledger: PipelineLedger
    writer: OutputWriter
    output_root: str
    batch: BatchService
    fingerprint: str
    code_version: str
    summary: BatchRunSummary
    upstream: dict[str, LedgerRecord]


def _read_department(output: UpstreamOutput) -> str:
    """The document's department, from its chunks' metadata (every chunk carries the same)."""
    for chunk in output.chunks:
        return str(chunk.get("metadata", {}).get("department_name") or "")
    return ""


def _nodes(output: UpstreamOutput) -> list[TextNode]:
    return [TextNode.from_dict(dict(chunk)) for chunk in output.chunks]


def _fail(run: _Run, key: str, version: str, reason: str) -> None:
    logger.warning("%s failed: %s", key, reason)
    run.summary.failed.append((key, reason))
    run.ledger.record(
        [LedgerRecord.failed(run.source, run.spec.stage, key, version, code_version=run.code_version, reason=reason)]
    )


def _write_and_record(run: _Run, output: UpstreamOutput, nodes: list[TextNode]) -> None:
    """Write the document's output, then record it done. A failed write records nothing, so it stays submitted."""
    payload = run.spec.make_output(
        key=output.key,
        source_name=run.source,
        version=output.version,
        fingerprint=run.fingerprint,
        code_version=run.code_version,
        chunks=[node.to_dict() for node in nodes],
    )
    output_key = f"{run.source}/{output.key}.json"
    run.writer.write(output_key, payload)
    run.ledger.record(
        [
            LedgerRecord.done(
                run.source,
                run.spec.stage,
                output.key,
                output.version,
                code_version=run.code_version,
                output_location=f"{run.output_root}/{output_key}",
            )
        ]
    )


def _finish_document(run: _Run, submitted: LedgerRecord, answers: dict[str, str | None]) -> None:
    """Write one submitted document from its job's answers, or record why it cannot be."""
    key: str = submitted.document_key
    current: LedgerRecord | None = run.upstream.get(key)
    if current is None or current.version != submitted.version or not current.output_location:
        run.summary.stale += 1
        run.ledger.delete([submitted])
        return
    try:
        output: UpstreamOutput = run.spec.read_upstream(current.output_location)
    except OutputMissingError:
        run.summary.upstream_missing.append(key)
        run.ledger.delete([submitted])
        return
    if output.version != submitted.version:
        run.summary.stale += 1
        run.ledger.delete([submitted])
        return

    nodes: list[TextNode] = _nodes(output)
    unanswered: int = sum(answers.get(node.id_) is None for node in nodes)
    if unanswered:
        _fail(run, key, submitted.version, f"no answer for {unanswered} of {len(nodes)} chunks")
        return
    parsed: list[Any] = [run.spec.parse(str(answers[node.id_])) for node in nodes]
    if sum(run.spec.count(value) for value in parsed) == 0:
        _fail(run, key, submitted.version, run.spec.nothing_reason)
        return
    for node, value in zip(nodes, parsed, strict=True):
        node.metadata[run.spec.metadata_key] = value
    _write_and_record(run, output, nodes)
    run.summary.collected += 1


def _collect(run: _Run) -> None:
    """Look at every job the ledger has documents submitted to."""
    by_job: dict[str, list[LedgerRecord]] = defaultdict(list)
    for record in run.ledger.records(run.source, run.spec.stage):
        if record.status is Status.SUBMITTED and record.job_arn:
            by_job[record.job_arn].append(record)

    for job_arn, records in by_job.items():
        job = JobRef(job_arn, str(records[0].manifest_key))
        status: JobStatus = run.batch.status(job)
        if status.state is JobState.RUNNING:
            run.summary.jobs_running += 1
            run.summary.waiting += len(records)
        elif status.state is JobState.FAILED:
            logger.warning("batch job %s ended %s: %s", job_arn, status.bedrock_status, status.message)
            run.summary.jobs_failed.append((job_arn, status.bedrock_status, status.message))
            run.ledger.delete(records)
        else:
            answers: dict[str, str | None] = run.batch.collect(job)
            run.summary.jobs_finished += 1
            for record in records:
                _finish_document(run, record, answers)


def _find_pending(run: _Run, options: RunOptions) -> list[str]:
    """The keys still to submit, newest first. Counts what it leaves out."""
    with_output: dict[str, LedgerRecord] = {key: r for key, r in run.upstream.items() if r.output_location}
    run.summary.upstream_done = len(run.upstream)
    run.summary.no_upstream_output = len(run.upstream) - len(with_output)
    versions: dict[str, str] = {
        key: r.version for key, r in sorted(with_output.items(), key=lambda item: item[1].version, reverse=True)
    }
    todo: list[str] = pending(
        versions, run.ledger.records(run.source, run.spec.stage), retry_failed=options.retry_failed
    )
    run.summary.already_done = len(versions) - len(todo)
    return todo


def _read_pending(run: _Run, todo: list[str], options: RunOptions) -> Iterator[UpstreamOutput]:
    """Read the pending documents' upstream outputs one at a time, as far as the limit. Counts what it skips."""
    wanted: set[str] | None = None if options.departments is None else {name_key(d) for d in options.departments}
    for key in todo:
        if options.limit is not None and run.summary.attempted >= options.limit:
            break
        record: LedgerRecord = run.upstream[key]
        try:
            output: UpstreamOutput = run.spec.read_upstream(str(record.output_location))
        except OutputMissingError:
            logger.warning("no upstream output for %s at %s", key, record.output_location)
            run.summary.upstream_missing.append(key)
            continue
        if output.version != record.version:
            logger.warning("upstream output of %s is at version %s, not %s", key, output.version, record.version)
            run.summary.upstream_missing.append(key)
            continue
        if wanted is not None and name_key(_read_department(output)) not in wanted:
            run.summary.other_department += 1
            continue
        run.summary.attempted += 1
        yield output


def _submit(run: _Run, options: RunOptions) -> None:
    """Put the pending documents into one job and record them as submitted."""
    documents: list[UpstreamOutput] = []
    requests: list[BatchRecord] = []
    for output in _read_pending(run, _find_pending(run, options), options):
        nodes: list[TextNode] = _nodes(output)
        if not nodes:
            _fail(run, output.key, output.version, "no chunks")
            continue
        documents.append(output)
        requests += [BatchRecord(node.id_, run.spec.render(node)) for node in nodes]
    if not documents:
        return

    submission: Submission = run.batch.submit(requests)
    run.ledger.record(
        [
            LedgerRecord.submitted(
                run.source,
                run.spec.stage,
                output.key,
                output.version,
                code_version=run.code_version,
                job_arn=submission.job.job_arn,
                manifest_key=submission.job.manifest_key,
            )
            for output in documents
        ]
    )
    run.summary.submitted = len(documents)
    run.summary.records = submission.records
    run.summary.padding = submission.padding
    run.summary.job = submission.job.job_arn


def run_batch_stage(
    *,
    spec: BatchStageSpec,
    source: str,
    upstream_records: Iterable[LedgerRecord],
    ledger: PipelineLedger,
    writer: OutputWriter,
    output_root: str,
    batch: BatchService,
    fingerprint: str,
    code_version: str,
    options: RunOptions = RunOptions(),
) -> BatchRunSummary:
    """Collect earlier jobs' answers, then submit what is pending as one new job. Does not wait for any job.

    Args:
        spec: The stage's prompt, parser and output.
        source: The source's key, for example `gats_business_cases`.
        upstream_records: The previous stage's ledger records for the source.
        ledger: This stage's real ledger. A local copy would hide what a task has submitted.
        writer: Where outputs go. It is given `{source}/{document key}.json`.
        output_root: Prefix of the output location recorded in the ledger.
        batch: Submits, checks and collects jobs.
        fingerprint: Of the model settings and prompt `batch` uses, recorded in each output collected.
        code_version: The version of this code, recorded with each output and record.
        options: The limit (documents put into the new job), retry and departments. They apply to the new job, not
            to collecting.

    Returns:
        What the run did.

    Raises:
        Exception: Whatever `batch`, `spec.read_upstream` (other than a missing output) or the writer raises.
            Records written before the error stay.
    """
    summary = BatchRunSummary()
    run = _Run(
        spec,
        source,
        ledger,
        writer,
        output_root,
        batch,
        fingerprint,
        code_version,
        summary,
        latest_done_records(upstream_records),
    )
    _collect(run)
    _submit(run, options)
    return summary
