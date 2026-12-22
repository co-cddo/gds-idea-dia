"""The propositions stage: ask the model for each chunk's propositions and write them.

For one source, a run:

1. Takes the chunk stage's done records, newest document first, one version per document, and
   leaves out the documents this stage already has at that version (`pending`).
2. For each pending document, until `limit` are attempted: reads its chunk output, asks the model for
   each chunk's propositions, writes the output, and only then records the document as done.

A document is recorded as failed only for its own problem: the model rejects one of its chunks
(`DocumentExtractionError`), or it comes back with no propositions at all. Any other error, such as an
expired login or throttling that outlasted the retries, stops the run, so it does not mark every remaining
document as failed.

Not recorded, so a later run looks at them again: a chunk record with no output location, and a chunk
output that is missing or at another version.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from llama_index.core.schema import TextNode

from dia.chunking.embedder import CHARS_PER_TOKEN, GBP_PER_USD
from dia.extraction.propositions import (
    INPUT_PRICE_PER_1000_TOKENS_USD,
    OUTPUT_PRICE_PER_1000_TOKENS_USD,
    OUTPUT_TOKENS_PER_INPUT_TOKEN,
    PROMPT_TEMPLATE,
    PROPOSITIONS_METADATA_KEY,
    DocumentExtractionError,
)
from dia.pipeline.models import ChunkOutput, PropositionsOutput
from dia.pipeline.output_reader import OutputMissingError, read_chunk_output
from dia.pipeline.run_options import RunOptions
from dia.pipeline_ledger import LedgerRecord, PipelineLedger, Stage, latest_done_records, pending
from dia.sources.gats_sidecars import name_key
from dia.writers import OutputWriter

logger = logging.getLogger(__name__)

ExtractPropositions = Callable[[Sequence[TextNode]], list[list[str]]]
ChunkReader = Callable[[str], ChunkOutput]


@dataclass
class PropositionsRunSummary:
    """What a run did.

    Attributes:
        chunk_done: Documents the chunk stage has done.
        no_chunk_output: Of those, ones with no output location. Not recorded.
        other_department: Pending documents read and left out because they are not of the chosen departments.
        already_done: Documents this stage had at their current version.
        chunk_missing: Chosen documents whose chunk output is missing or at another version. Not recorded.
        attempted: Documents asked about, whether they worked or not.
        done: Documents written and recorded.
        failed: Documents recorded as failed, with the reason.
        chunks: Chunks sent to the model.
        propositions: Propositions written.
    """

    chunk_done: int = 0
    no_chunk_output: int = 0
    other_department: int = 0
    already_done: int = 0
    chunk_missing: list[str] = field(default_factory=list)
    attempted: int = 0
    done: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    chunks: int = 0
    propositions: int = 0


def _read_department(output: ChunkOutput) -> str:
    """The document's department, from its chunks' metadata (every chunk carries the same)."""
    if not output.chunks:
        return ""
    return str(output.chunks[0].get("metadata", {}).get("department_name") or "")


def _find_pending(
    source: str,
    chunk_records: Iterable[LedgerRecord],
    ledger: PipelineLedger,
    options: RunOptions,
    summary: PropositionsRunSummary,
) -> dict[str, LedgerRecord]:
    """The chunk record of each document still to do, newest first, keyed by document key.

    Counts what it leaves out in `summary`.
    """
    records_by_key: dict[str, LedgerRecord] = latest_done_records(chunk_records)
    summary.chunk_done = len(records_by_key)
    with_output: dict[str, LedgerRecord] = {key: r for key, r in records_by_key.items() if r.output_location}
    summary.no_chunk_output = len(records_by_key) - len(with_output)
    versions: dict[str, str] = {
        key: r.version for key, r in sorted(with_output.items(), key=lambda item: item[1].version, reverse=True)
    }
    todo: list[str] = pending(versions, ledger.records(source, Stage.PROPOSITIONS), retry_failed=options.retry_failed)
    summary.already_done = len(versions) - len(todo)
    return {key: with_output[key] for key in todo}


def _read_pending(
    pending_records: dict[str, LedgerRecord],
    read_output: ChunkReader,
    options: RunOptions,
    summary: PropositionsRunSummary,
) -> Iterator[ChunkOutput]:
    """Read the pending documents' chunk outputs one at a time, as far as the limit.

    Counts what it skips in `summary`, which it updates as the caller takes each document.
    """
    wanted: set[str] | None = None if options.departments is None else {name_key(d) for d in options.departments}
    for key, chunk_record in pending_records.items():
        if options.limit is not None and summary.attempted >= options.limit:
            break
        try:
            output: ChunkOutput = read_output(chunk_record.output_location)
        except OutputMissingError:
            logger.warning("no chunk output for %s at %s", key, chunk_record.output_location)
            summary.chunk_missing.append(key)
            continue
        if output.version != chunk_record.version:
            logger.warning("chunk output of %s is at version %s, not %s", key, output.version, chunk_record.version)
            summary.chunk_missing.append(key)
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

    def fail(self, chunk_output: ChunkOutput, reason: str) -> None:
        """Record that the document failed and why."""
        logger.warning("%s failed: %s", chunk_output.key, reason)
        self.ledger.record(
            [
                LedgerRecord.failed(
                    self.source,
                    Stage.PROPOSITIONS,
                    chunk_output.key,
                    chunk_output.version,
                    code_version=self.code_version,
                    reason=reason,
                )
            ]
        )

    def write_done(self, chunk_output: ChunkOutput, nodes: list[TextNode]) -> None:
        """Write the document's output, then record it as done. A failed write records nothing."""
        result = PropositionsOutput(
            key=chunk_output.key,
            source_name=self.source,
            version=chunk_output.version,
            fingerprint=self.fingerprint,
            code_version=self.code_version,
            proposed_at=datetime.now(tz=UTC).isoformat(),
            chunks=[node.to_dict() for node in nodes],
        )
        output_key = f"{self.source}/{chunk_output.key}.json"
        self.writer.write(output_key, asdict(result))
        self.ledger.record(
            [
                LedgerRecord.done(
                    self.source,
                    Stage.PROPOSITIONS,
                    chunk_output.key,
                    chunk_output.version,
                    code_version=self.code_version,
                    output_location=f"{self.output_root}/{output_key}",
                )
            ]
        )


def _extract_document_propositions(nodes: list[TextNode], extract: ExtractPropositions) -> list[TextNode]:
    """Ask the model for each chunk's propositions and add them to the chunk's metadata.

    Returns:
        The same nodes, each with its propositions under `PROPOSITIONS_METADATA_KEY`.

    Raises:
        DocumentExtractionError: The model rejects a chunk, or no chunk has any proposition.
        RuntimeError: `extract` gives a different number of results than chunks.
    """
    proposed: list[list[str]] = extract(nodes)
    if len(proposed) != len(nodes):
        raise RuntimeError(f"the extractor gave {len(proposed)} results for {len(nodes)} chunks")
    if not any(proposed):
        raise DocumentExtractionError("no propositions")
    for node, propositions in zip(nodes, proposed, strict=True):
        node.metadata[PROPOSITIONS_METADATA_KEY] = propositions
    return nodes


def _process_document(
    recorder: _DocumentRecorder,
    chunk_output: ChunkOutput,
    extract: ExtractPropositions,
    summary: PropositionsRunSummary,
) -> None:
    """Extract one document's propositions, then write and record it, or record why it failed."""
    nodes: list[TextNode] = [TextNode.from_dict(dict(chunk)) for chunk in chunk_output.chunks]
    summary.chunks += len(nodes)
    try:
        nodes = _extract_document_propositions(nodes, extract)
    except DocumentExtractionError as error:
        summary.failed.append((chunk_output.key, str(error)))
        recorder.fail(chunk_output, str(error))
        return

    recorder.write_done(chunk_output, nodes)
    summary.done += 1
    summary.propositions += sum(len(node.metadata[PROPOSITIONS_METADATA_KEY]) for node in nodes)


def run_propositions_stage(
    *,
    source: str,
    chunk_records: Iterable[LedgerRecord],
    ledger: PipelineLedger,
    writer: OutputWriter,
    output_root: str,
    extract: ExtractPropositions,
    fingerprint: str,
    code_version: str,
    read_output: ChunkReader = read_chunk_output,
    options: RunOptions = RunOptions(),
) -> PropositionsRunSummary:
    """Run the propositions stage for one source.

    Args:
        source: The source's key, for example `gats_business_cases`.
        chunk_records: The chunk stage's ledger records for the source.
        ledger: This stage's ledger for the run (see `open_ledger`).
        writer: Where outputs go. It is given `{source}/{document key}.json`.
        output_root: Prefix of the output location recorded in the ledger.
        extract: Gives each chunk's propositions, in order (a `dia.extraction.propositions.PropositionExtractor`).
            Raises `DocumentExtractionError` for a chunk the model rejects, which fails that document; anything
            else it raises stops the run.
        fingerprint: Of the model settings and prompt `extract` uses, recorded in each output.
        code_version: The version of this code, recorded with each output and record.
        read_output: Reads a chunk output from its `output_location`.
        options: The limit, retry and departments.

    Returns:
        What the run did.

    Raises:
        Exception: Whatever `extract`, `read_output` (other than a missing output) or the writer
            raises. Documents recorded before the error stay recorded.
    """
    summary = PropositionsRunSummary()
    pending_records = _find_pending(source, chunk_records, ledger, options, summary)
    recorder = _DocumentRecorder(
        source=source,
        ledger=ledger,
        writer=writer,
        output_root=output_root,
        fingerprint=fingerprint,
        code_version=code_version,
    )

    for chunk_output in _read_pending(pending_records, read_output, options, summary):
        _process_document(recorder, chunk_output, extract, summary)
    return summary


@dataclass(frozen=True)
class PropositionsEstimate:
    """What a run would send to the model, and roughly what it would cost. Nothing is called to work this out.

    Attributes:
        summary: The documents found and left out, as in a run (`attempted` is how many would be asked about).
        chunks: Chunks that would be sent, one model call each.
        characters: Characters that would be sent: each chunk's text plus the prompt around it.
    """

    summary: PropositionsRunSummary
    chunks: int
    characters: int

    @property
    def input_tokens(self) -> int:
        """Rough: characters over `CHARS_PER_TOKEN`."""
        return self.characters // CHARS_PER_TOKEN

    @property
    def output_tokens(self) -> int:
        """A guess: the model's answer as a fixed share of what it was sent."""
        return round(self.input_tokens * OUTPUT_TOKENS_PER_INPUT_TOKEN)

    @property
    def cost_gbp(self) -> float:
        """Rough: input and output tokens at the model's on-demand prices (in US dollars), converted at a fixed rate."""
        dollars = (
            self.input_tokens / 1000 * INPUT_PRICE_PER_1000_TOKENS_USD
            + self.output_tokens / 1000 * OUTPUT_PRICE_PER_1000_TOKENS_USD
        )
        return dollars * GBP_PER_USD


def estimate_propositions_run(
    *,
    source: str,
    chunk_records: Iterable[LedgerRecord],
    ledger: PipelineLedger,
    read_output: ChunkReader = read_chunk_output,
    options: RunOptions = RunOptions(),
) -> PropositionsEstimate:
    """Work out what `run_propositions_stage` would send with the same arguments, without calling the model or writing.

    It reads each pending document's chunk output, so it takes about as long as reading them. It does not know
    which chunks the answer cache already holds, so a repeated run costs less than it says.

    Returns:
        The chunks and characters the run would send, and the documents found.
    """
    summary = PropositionsRunSummary()
    pending_records = _find_pending(source, chunk_records, ledger, options, summary)
    chunks = characters = 0
    for chunk_output in _read_pending(pending_records, read_output, options, summary):
        chunks += len(chunk_output.chunks)
        characters += sum(len(chunk["text"]) + len(PROMPT_TEMPLATE) for chunk in chunk_output.chunks)
    return PropositionsEstimate(summary, chunks, characters)
