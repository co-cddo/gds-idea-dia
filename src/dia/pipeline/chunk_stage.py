"""The chunk stage: split each document's text into chunks and write them.

For one source, a run:

1. Takes the text stage's done records, newest document first, one version per document, and
   leaves out the documents this stage already has at that version (`pending`).
2. For each pending document, until `limit` are attempted: reads its text output, splits it into
   sentence windows, embeds them, cuts the chunks, writes the output, and only then records the
   document as done.

A document is recorded as failed only for its own problem: one of its windows cannot be embedded
(`DocumentEmbeddingError`), or it gives no chunks. Any other error, such as an expired login or a failed
batch job, stops the run, so it does not mark every remaining document as failed.

Not recorded, so a later run looks at them again: a text record with no output location, and a
text output that is missing or at another version.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from llama_index.core.schema import TextNode

from dia.chunking.embedder import DocumentEmbeddingError
from dia.chunking.nodes import build_chunks
from dia.chunking.semantic import WindowedText, build_windows, replay
from dia.config import ChunkingConfig
from dia.pipeline.models import ChunkOutput, TextExtractionOutput
from dia.pipeline.text_reader import TextOutputMissingError, read_text_output
from dia.pipeline_ledger import LedgerRecord, PipelineLedger, Stage, Status, pending
from dia.writers import OutputWriter

logger = logging.getLogger(__name__)

Embedder = Callable[[Sequence[str]], list[list[float]]]
TextReader = Callable[[str], TextExtractionOutput]


@dataclass
class ChunkRunSummary:
    """What a run did.

    Attributes:
        text_done: Documents the text stage has done.
        no_text_output: Of those, ones with no output location. Not recorded.
        already_done: Documents this stage had at their current version.
        text_missing: Chosen documents whose text output is missing or at another version. Not recorded.
        attempted: Documents chunked, whether they worked or not.
        done: Documents chunked, written and recorded.
        failed: Documents recorded as failed, with the reason.
        windows: Sentence windows embedded.
        chunks: Chunks written.
    """

    text_done: int = 0
    no_text_output: int = 0
    already_done: int = 0
    text_missing: list[str] = field(default_factory=list)
    attempted: int = 0
    done: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    windows: int = 0
    chunks: int = 0


def _latest_text_records(records: Iterable[LedgerRecord]) -> dict[str, LedgerRecord]:
    """The newest done text record of each document."""
    latest: dict[str, LedgerRecord] = {}
    for record in records:
        if record.status is not Status.DONE:
            continue
        current: LedgerRecord | None = latest.get(record.document_key)
        if current is None or record.version > current.version:
            latest[record.document_key] = record
    return latest


@dataclass(frozen=True)
class ChunkRunOptions:
    """How much a run does.

    Attributes:
        limit: Attempt at most this many documents, newest first. None for all.
        retry_failed: Do documents that failed at their current version again.
    """

    limit: int | None = None
    retry_failed: bool = False

    def __post_init__(self) -> None:
        if self.limit is not None and self.limit < 1:
            raise ValueError("limit must be at least 1")


@dataclass(frozen=True)
class _Prepared:
    """A document read and split into windows, waiting to be embedded."""

    text_output: TextExtractionOutput
    split: WindowedText


def _read_pending(
    todo: list[str],
    with_output: dict[str, LedgerRecord],
    read_output: TextReader,
    options: ChunkRunOptions,
    summary: ChunkRunSummary,
    config: ChunkingConfig,
) -> Iterable[_Prepared]:
    """Read and split the pending documents one at a time, as far as the limit. Counts what it skips."""
    for key in todo:
        if options.limit is not None and summary.attempted >= options.limit:
            break
        text_record: LedgerRecord = with_output[key]
        try:
            text_output: TextExtractionOutput = read_output(text_record.output_location)
        except TextOutputMissingError:
            logger.warning("no text output for %s at %s", key, text_record.output_location)
            summary.text_missing.append(key)
            continue
        if text_output.version != text_record.version:
            logger.warning("text output of %s is at version %s, not %s", key, text_output.version, text_record.version)
            summary.text_missing.append(key)
            continue
        summary.attempted += 1
        split: WindowedText = build_windows(text_output.text, config)
        yield _Prepared(text_output, split)


def _embed_document(prepared: _Prepared, embed: Embedder, summary: ChunkRunSummary) -> list[list[float]]:
    """Embed the document's windows, one embedding per window. No windows means no call."""
    texts: list[str] = prepared.split.windows
    embeddings: list[list[float]] = embed(texts) if texts else []
    if len(embeddings) != len(texts):
        raise RuntimeError(f"embed gave {len(embeddings)} results for {len(texts)} texts")
    summary.windows += len(texts)
    return embeddings


@dataclass(frozen=True)
class _Output:
    """Where and how a run writes and records each document."""

    source: str
    ledger: PipelineLedger
    writer: OutputWriter
    output_root: str
    config: ChunkingConfig
    fingerprint: str
    code_version: str


def _record_failed(out: _Output, prepared: _Prepared, reason: str) -> None:
    out.ledger.record(
        [
            LedgerRecord.failed(
                out.source,
                Stage.CHUNK,
                prepared.text_output.key,
                prepared.text_output.version,
                code_version=out.code_version,
                reason=reason,
            )
        ]
    )


def _write_and_record(out: _Output, text_output: TextExtractionOutput, nodes: list[TextNode]) -> None:
    """Write the document's output, then record it as done. A failed write records nothing."""
    chunk_output = ChunkOutput(
        key=text_output.key,
        source_name=out.source,
        version=text_output.version,
        fingerprint=out.fingerprint,
        code_version=out.code_version,
        chunked_at=datetime.now(tz=UTC).isoformat(),
        chunks=[node.to_dict() for node in nodes],
    )
    output_key = f"{out.source}/{text_output.key}.json"
    out.writer.write(output_key, asdict(chunk_output))
    out.ledger.record(
        [
            LedgerRecord.done(
                out.source,
                Stage.CHUNK,
                text_output.key,
                text_output.version,
                code_version=out.code_version,
                output_location=f"{out.output_root}/{output_key}",
            )
        ]
    )


def _fail_document(out: _Output, prepared: _Prepared, reason: str, summary: ChunkRunSummary) -> None:
    """Record that the document failed and why, and count it."""
    key: str = prepared.text_output.key
    logger.warning("%s failed: %s", key, reason)
    summary.failed.append((key, reason))
    _record_failed(out, prepared, reason)


def _finish_document(
    out: _Output, prepared: _Prepared, embeddings: list[list[float]], summary: ChunkRunSummary
) -> None:
    """Cut one document's chunks from its embeddings and write and record it, or record why it failed."""
    nodes: list[TextNode] = build_chunks(prepared.text_output, replay(prepared.split, embeddings, out.config))
    if not nodes:
        _fail_document(out, prepared, "no chunks", summary)
        return

    _write_and_record(out, prepared.text_output, nodes)
    summary.done += 1
    summary.chunks += len(nodes)


def run_chunk_stage(
    *,
    source: str,
    text_records: Iterable[LedgerRecord],
    ledger: PipelineLedger,
    writer: OutputWriter,
    output_root: str,
    embed: Embedder,
    config: ChunkingConfig,
    embeddings_model: str,
    code_version: str,
    read_output: TextReader = read_text_output,
    options: ChunkRunOptions = ChunkRunOptions(),
) -> ChunkRunSummary:
    """Run the chunk stage for one source.

    Args:
        source: The source's key, for example `gats_business_cases`.
        text_records: The text stage's ledger records for the source.
        ledger: This stage's ledger for the run (see `open_ledger`).
        writer: Where outputs go. It is given `{source}/{document key}.json`.
        output_root: Prefix of the output location recorded in the ledger.
        embed: Gives one vector per text, in order. Raises `DocumentEmbeddingError` for a text the
            model rejects, which fails that document; anything else it raises stops the run.
        config: The chunking settings.
        embeddings_model: The model `embed` uses, recorded in the output's fingerprint.
        code_version: The version of this code, recorded with each output and record.
        read_output: Reads a text output from its `output_location`.
        options: The limit and retry.

    Returns:
        What the run did.

    Raises:
        Exception: Whatever `embed`, `read_output` (other than a missing output) or the writer
            raises. Documents recorded before the error stay recorded.
    """
    summary = ChunkRunSummary()
    records_by_key: dict[str, LedgerRecord] = _latest_text_records(text_records)
    summary.text_done = len(records_by_key)
    with_output: dict[str, LedgerRecord] = {key: r for key, r in records_by_key.items() if r.output_location}
    summary.no_text_output = len(records_by_key) - len(with_output)

    versions: dict[str, str] = {
        key: r.version for key, r in sorted(with_output.items(), key=lambda item: item[1].version, reverse=True)
    }
    todo: list[str] = pending(versions, ledger.records(source, Stage.CHUNK), retry_failed=options.retry_failed)
    summary.already_done = len(versions) - len(todo)
    out = _Output(source, ledger, writer, output_root, config, config.fingerprint(embeddings_model), code_version)

    for prepared in _read_pending(todo, with_output, read_output, options, summary, config):
        try:
            embeddings: list[list[float]] = _embed_document(prepared, embed, summary)
        except DocumentEmbeddingError as error:
            _fail_document(out, prepared, str(error), summary)
            continue
        _finish_document(out, prepared, embeddings, summary)
    return summary
