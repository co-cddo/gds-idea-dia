"""Tests for dia.pipeline.text_stage: one run of the text stage against a fake bucket."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from dia.pipeline.text_stage import label_metadata, run_text_stage
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status
from dia.sources.models import ResolvedLocation
from dia.sources.sidecar import Sidecar, parse_date
from dia.writers import InMemoryWriter

FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = "gats_business_cases"
BUCKET = "source-bucket"
LOCATION = ResolvedLocation(bucket=BUCKET, prefix="files/", cross_account=True, ours=False)
OUTPUT_ROOT = "s3://out"
OLD_VERSION = "2020-01-01T00:00:00Z"
PDF = (FIXTURES / "sample.pdf").read_bytes()
DOCX = (FIXTURES / "sample.docx").read_bytes()


def _label(**attributes) -> bytes:
    attributes = {"document_type": "business_case", **attributes}
    return json.dumps({"metadataAttributes": attributes}).encode()


class S3Spy:
    """Wraps a boto3 client, records the keys read, and can make some reads fail."""

    def __init__(self, client, fail=None):
        self._client = client
        self._fail = fail or {}
        self.read = []

    def get_object(self, **kwargs):
        self.read.append(kwargs["Key"])
        if kwargs["Key"] in self._fail:
            raise ClientError({"Error": {"Code": self._fail[kwargs["Key"]], "Message": "x"}}, "GetObject")
        return self._client.get_object(**kwargs)

    def __getattr__(self, name):
        return getattr(self._client, name)


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        yield client


@pytest.fixture
def ledger(tmp_path):
    return LocalLedger(tmp_path / "ledger")


@pytest.fixture
def writer():
    return InMemoryWriter()


def _put(s3, key, body):
    s3.put_object(Bucket=BUCKET, Key=key, Body=body)


def _document(s3, name, body=PDF, **label):
    """A document with a label."""
    _put(s3, f"files/{name}", body)
    _put(s3, f"files/{name}.metadata.json", _label(**label))


def _run(s3, ledger, writer, **options):
    return run_text_stage(
        source=SOURCE,
        location=LOCATION,
        s3_client=s3,
        ledger=ledger,
        writer=writer,
        output_root=OUTPUT_ROOT,
        code_version="1.2.3",
        **options,
    )


def _records(ledger):
    return {record.document_key: record for record in ledger.records(SOURCE, Stage.TEXT)}


# --- a document that works ---


def test_a_document_with_a_label_is_extracted_written_and_recorded(s3, ledger, writer):
    _document(s3, "a.pdf", department_name="HM Revenue and Customs", date=20261124)

    summary = _run(s3, ledger, writer)

    output = writer.written[f"{SOURCE}/files/a.pdf.json"]
    assert "sample document for testing text extraction" in output["text"]
    assert output["chars"] == len(output["text"])
    assert output["key"] == "files/a.pdf"
    assert output["source_name"] == SOURCE
    assert output["content_type"] == "application/pdf"
    assert output["code_version"] == "1.2.3"
    assert output["metadata"] == {
        "document_type": "business_case",
        "department_name": "HM Revenue and Customs",
        "date": "2026-11-24",
    }
    record = _records(ledger)["files/a.pdf"]
    assert record.status is Status.DONE
    assert record.version == output["version"]
    assert record.output_location == f"s3://out/{SOURCE}/files/a.pdf.json"
    assert (summary.listed, summary.attempted, summary.done, summary.failed) == (1, 1, 1, [])


def test_a_word_document_is_extracted_too(s3, ledger, writer):
    _document(s3, "b.docx", body=DOCX)

    _run(s3, ledger, writer)

    output = writer.written[f"{SOURCE}/files/b.docx.json"]
    assert output["text"].strip()
    assert output["content_type"].endswith("wordprocessingml.document")


def test_metadata_leaves_out_fields_that_are_not_set_and_writes_the_date_as_text():
    sidecar = Sidecar(document_type="business_case", date=parse_date("2025"), alb="Some ALB")

    assert label_metadata(sidecar) == {"document_type": "business_case", "alb": "Some ALB", "date": "2025-01-01"}
    assert label_metadata(Sidecar(document_type="business_case")) == {"document_type": "business_case"}


def test_the_output_can_be_written_as_json(s3, ledger, tmp_path):
    from dia.writers import LocalOutputWriter

    _document(s3, "a.pdf", date=20261124)

    _run(s3, ledger, LocalOutputWriter(tmp_path / "out"))

    written = json.loads((tmp_path / "out" / SOURCE / "files" / "a.pdf.json").read_text())
    assert written["metadata"]["date"] == "2026-11-24"


# --- what is skipped ---


def test_a_second_run_does_nothing_for_documents_that_are_done(s3, ledger, writer):
    _document(s3, "a.pdf")
    _run(s3, ledger, writer)
    spy = S3Spy(s3)

    summary = _run(spy, ledger, InMemoryWriter())

    assert (summary.already_done, summary.attempted, summary.done) == (1, 0, 0)
    assert spy.read == []


def test_a_document_changed_since_it_was_done_is_done_again(s3, ledger, writer):
    _document(s3, "a.pdf")
    ledger.record([LedgerRecord.done(SOURCE, Stage.TEXT, "files/a.pdf", OLD_VERSION, code_version="old")])

    summary = _run(s3, ledger, writer)

    assert summary.done == 1
    assert {record.version for record in ledger.records(SOURCE, Stage.TEXT)} >= {OLD_VERSION}
    assert len(ledger.records(SOURCE, Stage.TEXT)) == 2


def test_a_pdf_with_no_label_is_counted_and_not_recorded(s3, ledger, writer):
    _put(s3, "files/a.pdf", PDF)

    summary = _run(s3, ledger, writer)

    assert summary.no_label == 1
    assert (writer.written, ledger.records(SOURCE, Stage.TEXT)) == ({}, [])


def test_a_label_that_does_not_parse_is_counted_and_not_recorded(s3, ledger, writer):
    _put(s3, "files/a.pdf", PDF)
    _put(s3, "files/a.pdf.metadata.json", json.dumps({"metadataAttributes": {"department": "Old format"}}).encode())
    _document(s3, "b.pdf")

    summary = _run(s3, ledger, writer)

    assert [key for key, _ in summary.bad_label] == ["files/a.pdf"]
    assert list(_records(ledger)) == ["files/b.pdf"]
    assert summary.done == 1


def test_a_document_with_a_fixed_label_is_picked_up_by_the_next_run(s3, ledger, writer):
    _put(s3, "files/a.pdf", PDF)
    _run(s3, ledger, writer)

    _put(s3, "files/a.pdf.metadata.json", _label())
    summary = _run(s3, ledger, writer)

    assert summary.done == 1


def test_files_no_extractor_reads_are_counted_and_not_recorded(s3, ledger, writer):
    _document(s3, "deck.pptx", body=b"x")
    _document(s3, "a.pdf")

    summary = _run(s3, ledger, writer)

    assert dict(summary.unsupported) == {".pptx": 1}
    assert list(_records(ledger)) == ["files/a.pdf"]


# --- failures ---


def test_a_document_that_cannot_be_extracted_is_recorded_as_failed_with_the_error(s3, ledger, writer):
    _document(s3, "bad.pdf", body=b"this is not a pdf")
    _document(s3, "good.pdf")

    summary = _run(s3, ledger, writer)

    record = _records(ledger)["files/bad.pdf"]
    assert record.status is Status.FAILED
    assert record.reason
    assert [key for key, _ in summary.failed] == ["files/bad.pdf"]
    assert summary.done == 1
    assert f"{SOURCE}/files/bad.pdf.json" not in writer.written


def test_a_failed_document_is_left_alone_until_retry_failed(s3, ledger, writer):
    _document(s3, "bad.pdf", body=b"this is not a pdf")
    _run(s3, ledger, writer)

    assert _run(s3, ledger, writer).attempted == 0
    assert _run(s3, ledger, writer, retry_failed=True).attempted == 1


def test_a_document_with_no_text_is_recorded_as_failed(s3, ledger, writer):
    _document(s3, "scan.pdf")

    with patch("dia.pipeline.text_stage.get_extractor") as get_extractor:
        get_extractor.return_value.extract.return_value = "  \n "
        summary = _run(s3, ledger, writer)

    assert _records(ledger)["files/scan.pdf"].reason == "no text extracted"
    assert summary.failed == [("files/scan.pdf", "no text extracted")]
    assert writer.written == {}


def test_a_document_deleted_since_the_listing_is_counted_and_not_recorded(s3, ledger, writer):
    _document(s3, "gone.pdf")
    _document(s3, "here.pdf")

    summary = _run(S3Spy(s3, fail={"files/gone.pdf": "NoSuchKey"}), ledger, writer)

    assert (summary.missing, summary.done) == (1, 1)
    assert list(_records(ledger)) == ["files/here.pdf"]


def test_an_s3_error_stops_the_run_and_does_not_record_documents_as_failed(s3, ledger, writer):
    _document(s3, "a.pdf")

    with pytest.raises(ClientError):
        _run(S3Spy(s3, fail={"files/a.pdf": "AccessDenied"}), ledger, writer)

    assert ledger.records(SOURCE, Stage.TEXT) == []


# --- the order rule ---


class FailingWriter(InMemoryWriter):
    def __init__(self, fail_on):
        super().__init__()
        self.fail_on = fail_on

    def write(self, key, payload):
        if self.fail_on in key:
            raise OSError("disk full")
        super().write(key, payload)


def test_a_document_whose_output_could_not_be_written_is_not_recorded(s3, ledger):
    _document(s3, "a.pdf")

    with pytest.raises(OSError, match="disk full"):
        _run(s3, ledger, FailingWriter("a.pdf"))

    assert ledger.records(SOURCE, Stage.TEXT) == []


def test_records_are_saved_a_batch_at_a_time_so_a_stopped_run_keeps_the_earlier_batches(s3, ledger):
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        _document(s3, name, date=20261124 if name != "c.pdf" else 20200101)

    with pytest.raises(OSError):
        _run(s3, ledger, FailingWriter("c.pdf"), batch_size=2, workers=1)

    assert sorted(_records(ledger)) == ["files/a.pdf", "files/b.pdf"]


# --- choosing documents ---


def test_limit_does_the_newest_documents_by_label_date_and_records_only_those(s3, ledger, writer):
    _document(s3, "old.pdf", date=20200101)
    _document(s3, "new.pdf", date=20261101)
    _document(s3, "mid.pdf", date=20240101)
    _document(s3, "undated.pdf")

    summary = _run(s3, ledger, writer, limit=2)

    assert sorted(_records(ledger)) == ["files/mid.pdf", "files/new.pdf"]
    assert (summary.attempted, summary.done) == (2, 2)


def test_a_limited_run_does_not_record_files_it_did_not_choose(s3, ledger, writer):
    _document(s3, "a.pdf", date=20261101)
    _document(s3, "deck.pptx", body=b"x")

    summary = _run(s3, ledger, writer, limit=1)

    assert list(_records(ledger)) == ["files/a.pdf"]
    assert dict(summary.unsupported) == {".pptx": 1}


def test_departments_limit_the_run_and_unmatched_ones_are_reported(s3, ledger, writer):
    _document(s3, "a.pdf", department_name="HM Revenue and Customs")
    _document(s3, "b.pdf", department_name="Cabinet Office")

    summary = _run(s3, ledger, writer, departments=["hm revenue and customs", "Nowhere"])

    assert list(_records(ledger)) == ["files/a.pdf"]
    assert summary.unmatched_departments == ["Nowhere"]


def test_labels_of_documents_already_done_are_not_read(s3, ledger, writer):
    _document(s3, "done.pdf")
    _run(s3, ledger, writer)
    _document(s3, "new.pdf")
    spy = S3Spy(s3)

    _run(spy, ledger, InMemoryWriter())

    assert "files/done.pdf.metadata.json" not in spy.read
    assert "files/new.pdf.metadata.json" in spy.read


def test_a_limit_below_one_is_refused_before_anything_is_listed_or_read(ledger, writer):
    client = MagicMock()

    with pytest.raises(ValueError, match="limit"):
        _run(client, ledger, writer, limit=0)

    assert client.mock_calls == []


def test_a_limit_below_one_is_refused(s3, ledger, writer):
    _document(s3, "a.pdf")

    with pytest.raises(ValueError, match="limit"):
        _run(s3, ledger, writer, limit=0)
