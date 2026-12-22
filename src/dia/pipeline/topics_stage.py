"""The topics stage: ask the model for each chunk's topics, entities and facts, and write them.

For one source, a run:

1. Takes the propositions stage's done records, newest document first, one version per document, and
   leaves out the documents this stage already has at that version (`pending`).
2. For each pending document, until `limit` are attempted: reads its propositions output, asks the model
   for each chunk's topics, writes the output, and only then records the document as done.

A document is recorded as failed only for its own problem: the model rejects one of its chunks
(`DocumentExtractionError`), or it comes back with no topics at all. Any other error, such as an
expired login or throttling that outlasted the retries, stops the run, so it does not mark every remaining
document as failed.

Not recorded, so a later run looks at them again: a propositions record with no output location, and a
propositions output that is missing or at another version.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from llama_index.core.schema import TextNode

from dia.extraction import pricing
from dia.extraction.errors import DocumentExtractionError
from dia.extraction.propositions import PROPOSITIONS_METADATA_KEY
from dia.extraction.topics import OUTPUT_TOKENS_PER_INPUT_TOKEN, PROMPT_TEMPLATE, TOPICS_METADATA_KEY
from dia.pipeline.models import PropositionsOutput, TopicsOutput
from dia.pipeline.output_reader import OutputMissingError, read_propositions_output
from dia.pipeline.run_options import RunOptions
from dia.pipeline_ledger import LedgerRecord, PipelineLedger, Stage, latest_done_records, pending
from dia.sources.gats_sidecars import name_key
from dia.writers import OutputWriter

logger = logging.getLogger(__name__)

ExtractTopics = Callable[[Sequence[TextNode]], list[dict[str, Any]]]
PropositionsReader = Callable[[str], PropositionsOutput]


@dataclass
class TopicsRunSummary:
    """What a run did.

    Attributes:
        propositions_done: Documents the propositions stage has done.
        no_propositions_output: Of those, ones with no output location. Not recorded.
        other_department: Pending documents read and left out because they are not of the chosen departments.
        already_done: Documents this stage had at their current version.
        propositions_missing: Chosen documents whose propositions output is missing or at another version.
            Not recorded.
        attempted: Documents asked about, whether they worked or not.
        done: Documents written and recorded.
        failed: Documents recorded as failed, with the reason.
        chunks: Chunks sent to the model.
        topics: Topics written.
    """

    propositions_done: int = 0
    no_propositions_output: int = 0
    other_department: int = 0
    already_done: int = 0
    propositions_missing: list[str] = field(default_factory=list)
    attempted: int = 0
    done: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    chunks: int = 0
    topics: int = 0


def _read_department(output: PropositionsOutput) -> str:
    """The document's department, from its chunks' metadata (every chunk carries the same)."""
    if not output.chunks:
        return ""
    return str(output.chunks[0].get("metadata", {}).get("department_name") or "")


def _find_pending(
    source: str,
    propositions_records: Iterable[LedgerRecord],
    ledger: PipelineLedger,
    options: RunOptions,
    summary: TopicsRunSummary,
) -> dict[str, LedgerRecord]:
    """The propositions record of each document still to do, newest first, keyed by document key.

    Counts what it leaves out in `summary`.
    """
    records_by_key: dict[str, LedgerRecord] = latest_done_records(propositions_records)
    summary.propositions_done = len(records_by_key)
    with_output: dict[str, LedgerRecord] = {key: r for key, r in records_by_key.items() if r.output_location}
    summary.no_propositions_output = len(records_by_key) - len(with_output)
    versions: dict[str, str] = {
        key: r.version for key, r in sorted(with_output.items(), key=lambda item: item[1].version, reverse=True)
    }
    todo: list[str] = pending(versions, ledger.records(source, Stage.TOPICS), retry_failed=options.retry_failed)
    summary.already_done = len(versions) - len(todo)
    return {key: with_output[key] for key in todo}


def _read_pending(
    pending_records: dict[str, LedgerRecord],
    read_output: PropositionsReader,
    options: RunOptions,
    summary: TopicsRunSummary,
) -> Iterator[PropositionsOutput]:
    """Read the pending documents' propositions outputs one at a time, as far as the limit.

    Counts what it skips in `summary`, which it updates as the caller takes each document.
    """
    wanted: set[str] | None = None if options.departments is None else {name_key(d) for d in options.departments}
    for key, record in pending_records.items():
        if options.limit is not None and summary.attempted >= options.limit:
            break
        try:
            output: PropositionsOutput = read_output(record.output_location)
        except OutputMissingError:
            logger.warning("no propositions output for %s at %s", key, record.output_location)
            summary.propositions_missing.append(key)
            continue
        if output.version != record.version:
            logger.warning("propositions output of %s is at version %s, not %s", key, output.version, record.version)
            summary.propositions_missing.append(key)
            continue
        if wanted is not None and name_key(_read_department(output)) not in wanted:
            summary.other_department += 1
            continue
        summary.attempted += 1
        yield output


@dataclass(frozen=True)
class _DocumentRecorder:
    """Writes each document's output and records the document as done or failed in the ledger."""

    source: str
    ledger: PipelineLedger
    writer: OutputWriter
    output_root: str
    fingerprint: str
    code_version: str

    def fail(self, document: PropositionsOutput, reason: str) -> None:
        """Record that the document failed and why."""
        logger.warning("%s failed: %s", document.key, reason)
        self.ledger.record(
            [
                LedgerRecord.failed(
                    self.source,
                    Stage.TOPICS,
                    document.key,
                    document.version,
                    code_version=self.code_version,
                    reason=reason,
                )
            ]
        )

    def write_done(self, document: PropositionsOutput, nodes: list[TextNode]) -> None:
        """Write the document's output, then record it as done. A failed write records nothing."""
        result = TopicsOutput(
            key=document.key,
            source_name=self.source,
            version=document.version,
            fingerprint=self.fingerprint,
            code_version=self.code_version,
            topics_extracted_at=datetime.now(tz=UTC).isoformat(),
            chunks=[node.to_dict() for node in nodes],
        )
        output_key = f"{self.source}/{document.key}.json"
        self.writer.write(output_key, asdict(result))
        self.ledger.record(
            [
                LedgerRecord.done(
                    self.source,
                    Stage.TOPICS,
                    document.key,
                    document.version,
                    code_version=self.code_version,
                    output_location=f"{self.output_root}/{output_key}",
                )
            ]
        )


def _extract_document_topics(nodes: list[TextNode], extract: ExtractTopics) -> list[TextNode]:
    """Ask the model for each chunk's topics and add them to the chunk's metadata.

    Returns:
        The same nodes, each with its topic collection under `TOPICS_METADATA_KEY`.

    Raises:
        DocumentExtractionError: The model rejects a chunk, or no chunk has any topic.
        RuntimeError: `extract` gives a different number of results than chunks.
    """
    collections: list[dict[str, Any]] = extract(nodes)
    if len(collections) != len(nodes):
        raise RuntimeError(f"extract gave {len(collections)} results for {len(nodes)} chunks")
    if not any(collection.get("topics") for collection in collections):
        raise DocumentExtractionError("no topics")
    for node, collection in zip(nodes, collections, strict=True):
        node.metadata[TOPICS_METADATA_KEY] = collection
    return nodes


def _process_document(
    recorder: _DocumentRecorder, document: PropositionsOutput, extract: ExtractTopics, summary: TopicsRunSummary
) -> None:
    """Extract one document's topics, then write and record it, or record why it failed."""
    nodes: list[TextNode] = [TextNode.from_dict(dict(chunk)) for chunk in document.chunks]
    summary.chunks += len(nodes)
    try:
        nodes = _extract_document_topics(nodes, extract)
    except DocumentExtractionError as error:
        summary.failed.append((document.key, str(error)))
        recorder.fail(document, str(error))
        return

    recorder.write_done(document, nodes)
    summary.done += 1
    summary.topics += sum(len(node.metadata[TOPICS_METADATA_KEY].get("topics", [])) for node in nodes)


def run_topics_stage(
    *,
    source: str,
    propositions_records: Iterable[LedgerRecord],
    ledger: PipelineLedger,
    writer: OutputWriter,
    output_root: str,
    extract: ExtractTopics,
    fingerprint: str,
    code_version: str,
    read_output: PropositionsReader = read_propositions_output,
    options: RunOptions = RunOptions(),
) -> TopicsRunSummary:
    """Run the topics stage for one source.

    Args:
        source: The source's key, for example `gats_business_cases`.
        propositions_records: The propositions stage's ledger records for the source.
        ledger: This stage's ledger for the run (see `open_ledger`).
        writer: Where outputs go. It is given `{source}/{document key}.json`.
        output_root: Prefix of the output location recorded in the ledger.
        extract: Gives each chunk's topic collection, in order (a `dia.extraction.topics.ChunkTopicExtractor`). Raises
            `DocumentExtractionError` for a chunk the model rejects, which fails that document; anything
            else it raises stops the run.
        fingerprint: Of the model settings, prompt and classifications `extract` uses, recorded in each output.
        code_version: The version of this code, recorded with each output and record.
        read_output: Reads a propositions output from its `output_location`.
        options: The limit, retry and departments.

    Returns:
        What the run did.

    Raises:
        Exception: Whatever `extract`, `read_output` (other than a missing output) or the writer
            raises. Documents recorded before the error stay recorded.
    """
    summary = TopicsRunSummary()
    pending_records = _find_pending(source, propositions_records, ledger, options, summary)
    recorder = _DocumentRecorder(
        source=source,
        ledger=ledger,
        writer=writer,
        output_root=output_root,
        fingerprint=fingerprint,
        code_version=code_version,
    )

    for document in _read_pending(pending_records, read_output, options, summary):
        _process_document(recorder, document, extract, summary)
    return summary


@dataclass(frozen=True)
class TopicsEstimate:
    """What a run would send to the model, and roughly what it would cost. Nothing is called to work this out.

    Attributes:
        summary: The documents found and left out, as in a run (`attempted` is how many would be asked about).
        chunks: Chunks that would be sent, one model call each.
        characters: Characters that would be sent: each chunk's propositions plus the prompt around it.
        model: The model the run would call, which sets the price.
    """

    summary: TopicsRunSummary
    chunks: int
    characters: int
    model: str

    @property
    def input_tokens(self) -> int:
        """Rough: characters over the usual characters per token."""
        return pricing.input_tokens(self.characters)

    @property
    def output_tokens(self) -> int:
        """A guess: the model's answer as a fixed share of what it was sent."""
        return round(self.input_tokens * OUTPUT_TOKENS_PER_INPUT_TOKEN)

    @property
    def cost_gbp(self) -> float:
        """Rough: input and output tokens at the model's on-demand prices, in pounds."""
        return pricing.cost_gbp(self.model, self.input_tokens, self.output_tokens)


def _chunk_characters(chunk: dict[str, Any]) -> int:
    """The characters of a chunk the model reads: its propositions, or its own text when it has none."""
    propositions: list[str] = chunk.get("metadata", {}).get(PROPOSITIONS_METADATA_KEY) or []
    return len("\n".join(propositions)) if propositions else len(chunk["text"])


def estimate_topics_run(
    *,
    source: str,
    model: str,
    propositions_records: Iterable[LedgerRecord],
    ledger: PipelineLedger,
    entity_classifications: Sequence[str],
    read_output: PropositionsReader = read_propositions_output,
    options: RunOptions = RunOptions(),
) -> TopicsEstimate:
    """Work out what `run_topics_stage` would send with the same arguments, without calling the model or writing.

    It reads each pending document's propositions output, so it takes about as long as reading them. It does not
    know which chunks the answer cache already holds, so a repeated run costs less than it says.

    Args:
        model: The model the run would call, which sets the price.
        entity_classifications: The list the prompt is filled with, which is part of what each call sends.

    Returns:
        The chunks and characters the run would send, and the documents found.
    """
    summary = TopicsRunSummary()
    pending_records = _find_pending(source, propositions_records, ledger, options, summary)
    around_each_chunk: int = len(PROMPT_TEMPLATE) + len("\n".join(entity_classifications))
    chunks = characters = 0
    for document in _read_pending(pending_records, read_output, options, summary):
        chunks += len(document.chunks)
        characters += sum(_chunk_characters(chunk) + around_each_chunk for chunk in document.chunks)
    return TopicsEstimate(summary, chunks, characters, model)
