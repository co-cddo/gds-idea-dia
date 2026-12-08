"""Tests for dia.sources.document_listing: listing a bucket's documents, versions and labels."""

import datetime as dt

import boto3
import pytest
from moto import mock_aws

from dia.sources.document_listing import NO_EXTENSION, list_documents

BUCKET = "source-bucket"


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        yield client


def _put(s3, *keys):
    for key in keys:
        s3.put_object(Bucket=BUCKET, Key=key, Body=b"x")


def test_supported_documents_are_listed_with_their_version(s3):
    _put(s3, "files/a.pdf", "files/b.docx")
    modified = s3.head_object(Bucket=BUCKET, Key="files/a.pdf")["LastModified"]

    listing = list_documents(s3, BUCKET, "files/")

    assert list(listing.versions) == ["files/a.pdf", "files/b.docx"]
    assert listing.versions["files/a.pdf"] == modified.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_a_document_is_labelled_only_if_its_own_label_exists(s3):
    _put(s3, "files/a.pdf", "files/a.pdf.metadata.json", "files/b.pdf", "files/c.docx.metadata.json")

    listing = list_documents(s3, BUCKET, "files/")

    assert listing.labelled == {"files/a.pdf"}
    assert set(listing.versions) == {"files/a.pdf", "files/b.pdf"}


def test_files_no_extractor_reads_are_counted_by_extension_and_not_listed(s3):
    _put(s3, "files/a.pptx", "files/b.PPTX", "files/c.xlsx", "files/noext", "files/d.pdf")

    listing = list_documents(s3, BUCKET, "files/")

    assert dict(listing.unsupported) == {".pptx": 2, ".xlsx": 1, NO_EXTENSION: 1}
    assert list(listing.versions) == ["files/d.pdf"]


def test_an_unsupported_file_is_counted_whether_or_not_it_has_a_label(s3):
    _put(s3, "files/a.pptx", "files/a.pptx.metadata.json")

    listing = list_documents(s3, BUCKET, "files/")

    assert dict(listing.unsupported) == {".pptx": 1}
    assert listing.labelled == frozenset()


def test_labels_other_json_files_and_folder_markers_are_not_counted_as_unsupported(s3):
    _put(s3, "files/", "files/a.pdf.metadata.json", "files/notes.json")

    listing = list_documents(s3, BUCKET, "files/")

    assert listing.unsupported == {}
    assert listing.versions == {}


def test_extensions_are_read_ignoring_case(s3):
    _put(s3, "files/A.PDF", "files/B.Docx")

    assert set(list_documents(s3, BUCKET, "files/").versions) == {"files/A.PDF", "files/B.Docx"}


def test_only_keys_under_the_prefix_are_listed(s3):
    _put(s3, "files/a.pdf", "other/b.pdf", "spend-controls-raw-data/export.csv")

    assert list(list_documents(s3, BUCKET, "files/").versions) == ["files/a.pdf"]


def test_more_than_one_page_of_keys_is_listed(s3):
    _put(s3, *(f"files/{n:04}.pdf" for n in range(1005)))

    assert len(list_documents(s3, BUCKET, "files/").versions) == 1005


def test_an_empty_prefix_gives_an_empty_listing(s3):
    listing = list_documents(s3, BUCKET, "files/")

    assert (listing.versions, listing.labelled, listing.unsupported) == ({}, frozenset(), {})
