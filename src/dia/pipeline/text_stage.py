"""The text stage: extract the text of each document and write it with the document's label.

For one source, a run:

1. Lists the bucket once (`list_documents`): each readable document and its version, which of
   them have a label, and a count of the files no extractor reads.
2. Leaves out the documents the ledger already has at their current version (`pending`).
3. Reads the labels of the pending documents that have one, and picks the ones to do:
   newest first by label date, for the chosen departments, up to `limit`.
4. Extracts each chosen document, writes its output, and only then records it in the ledger.
   Records are saved in batches, so a run that stops loses at most one batch of records. The
   outputs are already written, so those documents are simply done again.

A document is recorded as failed only for its own problem: its text cannot be extracted, or there
is none. A problem with S3 (no permission, an expired token) stops the run instead, so it does
not mark every remaining document as failed.

Not recorded, so a later run looks at them again: a document with no label or a label that does
not parse (fixing the label is enough), a document deleted since it was listed, and the files no
extractor reads (they are only counted).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError

from dia.extractors import content_type_for, get_extractor
from dia.pipeline.models import TextExtractionOutput
from dia.pipeline_ledger import LedgerRecord, PipelineLedger, Stage, pending
from dia.sources.document_listing import list_documents
from dia.sources.gats_sidecars import choose_documents, read_labels, unmatched_departments
from dia.sources.models import ResolvedLocation
from dia.sources.sidecar import Sidecar, SidecarError, from_json, sidecar_key
from dia.writers import OutputWriter

logger = logging.getLogger(__name__)

BATCH_SIZE = 100
WORKERS = 4
_MISSING_KEY_CODES = {"NoSuchKey", "404"}


@dataclass
class TextRunSummary:
    """What a run did.

    Attributes:
        listed: Readable documents (PDF and Word) in the bucket.
        unsupported: Files no extractor reads, by extension. They are counted and not recorded.
        already_done: Listed documents the ledger had at their current version.
        no_label: Pending documents with no label. Not recorded.
        bad_label: Pending documents whose label did not parse, with the error. Not recorded.
        unmatched_departments: Requested departments that no pending, labelled document belongs to.
        attempted: Documents chosen to do.
        done: Documents extracted, written and recorded.
        failed: Documents recorded as failed, with the reason.
        missing: Chosen documents that were deleted since the listing. Not recorded.
    """

    listed: int = 0
    unsupported: Counter[str] = field(default_factory=Counter)
    already_done: int = 0
    no_label: int = 0
    bad_label: list[tuple[str, str]] = field(default_factory=list)
    unmatched_departments: list[str] = field(default_factory=list)
    attempted: int = 0
    done: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    missing: int = 0


def label_metadata(sidecar: Sidecar) -> dict[str, Any]:
    """The label's fields as the output's `metadata`: plain JSON values, fields that are not set left out.

    The date is ISO (`2026-11-24`), which reads better to an LLM than the label's `20261124`.
    """
    metadata = sidecar.model_dump(mode="json", exclude_none=True)
    if sidecar.date is not None:
        metadata["date"] = sidecar.date.isoformat()
    return metadata


def _read_sidecars(s3_client: Any, bucket: str, keys: Iterable[str], summary: TextRunSummary) -> dict[str, Sidecar]:
    """Read and parse the label of each document. A label that does not parse is counted and left out."""
    keys = list(keys)
    texts = read_labels(s3_client, bucket, [sidecar_key(key) for key in keys])
    sidecars: dict[str, Sidecar] = {}
    for key in keys:
        try:
            sidecars[key] = from_json(texts[sidecar_key(key)])
        except SidecarError as error:
            logger.warning("bad label for %s: %s", key, error)
            summary.bad_label.append((key, str(error)))
    return sidecars


class _MissingError(Exception):
    """A document was deleted after it was listed."""


def _extract_and_write(
    key: str,
    version: str,
    sidecar: Sidecar,
    *,
    source: str,
    location: ResolvedLocation,
    s3_client: Any,
    writer: OutputWriter,
    output_root: str,
    code_version: str,
) -> LedgerRecord:
    """Do one document: download, extract, write its output, and return its ledger record.

    Raises:
        ValueError: If no extractor reads this type of file.
        _MissingError: If the document no longer exists.
        botocore.exceptions.ClientError: If S3 cannot be read.
        Exception: Whatever the writer raises. The document is then not recorded.
    """
    content_type = content_type_for(key)
    if content_type is None:
        raise ValueError(f"{key} is not a type an extractor reads")

    try:
        content = s3_client.get_object(Bucket=location.bucket, Key=key)["Body"].read()
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in _MISSING_KEY_CODES:
            raise _MissingError(key) from error
        raise

    try:
        text = get_extractor(content_type).extract(content)
    except Exception as error:
        logger.warning("could not extract %s: %s", key, error)
        return LedgerRecord.failed(
            source, Stage.TEXT, key, version, code_version=code_version, reason=f"{type(error).__name__}: {error}"
        )
    if not text.strip():
        logger.warning("no text in %s", key)
        return LedgerRecord.failed(
            source, Stage.TEXT, key, version, code_version=code_version, reason="no text extracted"
        )

    output = TextExtractionOutput(
        key=key,
        source_name=source,
        content_type=content_type,
        version=version,
        text=text,
        chars=len(text),
        metadata=label_metadata(sidecar),
        extracted_at=datetime.now(tz=UTC).isoformat(),
        code_version=code_version,
    )
    output_key = f"{source}/{key}.json"
    writer.write(output_key, asdict(output))
    return LedgerRecord.done(
        source, Stage.TEXT, key, version, code_version=code_version, output_location=f"{output_root}/{output_key}"
    )


def run_text_stage(
    *,
    source: str,
    location: ResolvedLocation,
    s3_client: Any,
    ledger: PipelineLedger,
    writer: OutputWriter,
    output_root: str,
    code_version: str,
    limit: int | None = None,
    departments: Iterable[str] | None = None,
    retry_failed: bool = False,
    batch_size: int = BATCH_SIZE,
    workers: int = WORKERS,
) -> TextRunSummary:
    """Run the text stage for one source.

    Args:
        source: The source's key, for example `gats_business_cases`. It names the ledger partition
            and the output folder.
        location: The bucket and prefix the documents are in.
        s3_client: An S3 client that can list and read the location.
        ledger: The ledger for this run (see `open_ledger`).
        writer: Where outputs go. It is given `{source}/{document key}.json`.
        output_root: Prefix of the output location recorded in the ledger, such as `s3://bucket` or a
            local folder.
        code_version: The version of this code, recorded with each output and record.
        limit: Do at most this many documents, newest label date first.
        departments: Do only documents of these departments.
        retry_failed: Do documents that failed at their current version again.
        batch_size: How many documents are done before their records are saved.
        workers: How many documents are downloaded and extracted at once.

    Returns:
        What the run did.

    Raises:
        botocore.exceptions.ClientError: If S3 cannot be listed or read. Documents recorded before
            the error stay recorded.
        ValueError: If `limit` is less than 1.
    """
    summary = TextRunSummary()
    listing = list_documents(s3_client, location.bucket, location.prefix)
    summary.listed = len(listing.versions)
    summary.unsupported = listing.unsupported

    todo = pending(listing.versions, ledger.records(source, Stage.TEXT), retry_failed=retry_failed)
    summary.already_done = len(listing.versions) - len(todo)
    labelled = [key for key in todo if key in listing.labelled]
    summary.no_label = len(todo) - len(labelled)
    for key in todo:
        if key not in listing.labelled:
            logger.info("no label for %s", key)

    sidecars = _read_sidecars(s3_client, location.bucket, labelled, summary)
    if departments is not None:
        departments = list(departments)
        summary.unmatched_departments = unmatched_departments(sidecars, departments)
    chosen: Mapping[str, Sidecar] = choose_documents(sidecars, limit, departments)
    summary.attempted = len(chosen)

    def do(key: str) -> LedgerRecord | None:
        try:
            return _extract_and_write(
                key,
                listing.versions[key],
                chosen[key],
                source=source,
                location=location,
                s3_client=s3_client,
                writer=writer,
                output_root=output_root,
                code_version=code_version,
            )
        except _MissingError:
            logger.warning("%s was deleted after it was listed", key)
            return None

    keys = list(chosen)
    with ThreadPoolExecutor(workers) as pool:
        for start in range(0, len(keys), batch_size):
            results = [record for record in pool.map(do, keys[start : start + batch_size]) if record is not None]
            summary.missing += len(keys[start : start + batch_size]) - len(results)
            ledger.record(results)
            summary.done += sum(1 for record in results if record.reason is None)
            summary.failed += [(record.document_key, record.reason) for record in results if record.reason]
    return summary
