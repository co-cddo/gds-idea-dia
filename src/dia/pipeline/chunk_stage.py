"""The chunk stage: split each document's text into chunks and write them.

For one source, a run:

1. Takes the text stage's done records, newest document first, one version per document, and
   leaves out the documents this stage already has at that version (`pending`).
2. For each document until `limit` are attempted: reads its text output, splits it into
   sentence windows, embeds them, cuts the chunks, writes the output, and only then records
   the document as done.

A document is recorded as failed only for its own problem: its windows cannot be embedded
(`DocumentEmbeddingError`), or it gives no chunks. Any other error, such as an expired login,
stops the run, so it does not mark every remaining document as failed.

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
        current = latest.get(record.document_key)
        if current is None or record.version > current.version:
            latest[record.document_key] = record
    return latest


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
    limit: int | None = None,
    retry_failed: bool = False,
) -> ChunkRunSummary:
    """Run the chunk stage for one source.

    Args:
        source: The source's key, for example `gats_business_cases`.
        text_records: The text stage's ledger records for the source.
        ledger: This stage's ledger for the run (see `open_ledger`).
        writer: Where outputs go. It is given `{source}/{document key}.json`.
        output_root: Prefix of the output location recorded in the ledger.
        embed: Gives one vector per text, in order. Raises `DocumentEmbeddingError` for a
            problem with the texts themselves; anything else it raises stops the run.
        config: The chunking settings.
        embeddings_model: The model `embed` uses, recorded in the output's fingerprint.
        code_version: The version of this code, recorded with each output and record.
        read_output: Reads a text output from its `output_location`.
        limit: Attempt at most this many documents, newest first.
        retry_failed: Do documents that failed at their current version again.

    Returns:
        What the run did.

    Raises:
        ValueError: If `limit` is less than 1.
        Exception: Whatever `embed`, `read_output` (other than a missing output) or the writer
            raises. Documents recorded before the error stay recorded.
    """
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")

    summary = ChunkRunSummary()
    records_by_key: dict[str, LedgerRecord] = _latest_text_records(text_records)
    summary.text_done = len(records_by_key)
    with_output = {key: r for key, r in records_by_key.items() if r.output_location}
    summary.no_text_output = len(records_by_key) - len(with_output)

    versions = {
        key: r.version for key, r in sorted(with_output.items(), key=lambda item: item[1].version, reverse=True)
    }
    todo = pending(versions, ledger.records(source, Stage.CHUNK), retry_failed=retry_failed)
    summary.already_done = len(versions) - len(todo)
    fingerprint: str = config.fingerprint(embeddings_model)

    for key in todo:
        if limit is not None and summary.attempted >= limit:
            break
        text_record = with_output[key]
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
        try:
            vectors = embed(split.windows) if split.windows else []
        except DocumentEmbeddingError as error:
            logger.warning("could not embed %s: %s", key, error)
            summary.failed.append((key, str(error)))
            ledger.record(
                [
                    LedgerRecord.failed(
                        source, Stage.CHUNK, key, text_output.version, code_version=code_version, reason=f"{error}"
                    )
                ]
            )
            continue
        summary.windows += len(split.windows)

        nodes: list[TextNode] = build_chunks(text_output, replay(split, vectors, config))
        if not nodes:
            logger.warning("no chunks for %s", key)
            summary.failed.append((key, "no chunks"))
            ledger.record(
                [
                    LedgerRecord.failed(
                        source, Stage.CHUNK, key, text_output.version, code_version=code_version, reason="no chunks"
                    )
                ]
            )
            continue

        output = ChunkOutput(
            key=key,
            source_name=source,
            version=text_output.version,
            fingerprint=fingerprint,
            code_version=code_version,
            chunked_at=datetime.now(tz=UTC).isoformat(),
            chunks=[node.to_dict() for node in nodes],
        )
        output_key = f"{source}/{key}.json"
        writer.write(output_key, asdict(output))
        ledger.record(
            [
                LedgerRecord.done(
                    source,
                    Stage.CHUNK,
                    key,
                    text_output.version,
                    code_version=code_version,
                    output_location=f"{output_root}/{output_key}",
                )
            ]
        )
        summary.done += 1
        summary.chunks += len(nodes)
    return summary
