"""Tests for dia.pipeline.output_reader."""

import json
from dataclasses import asdict

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from dia.pipeline.models import ChunkOutput, PropositionsOutput, TextExtractionOutput
from dia.pipeline.output_reader import (
    OutputMissingError,
    read_chunk_output,
    read_output_json,
    read_propositions_output,
    read_text_output,
)

TEXT = TextExtractionOutput(
    key="files/a.pdf",
    source_name="src",
    content_type="application/pdf",
    version="2026-11-24T10:15:00Z",
    text="Hello.",
    chars=6,
    metadata={"department_name": "HMRC"},
    extracted_at="2026-12-04T09:00:00+00:00",
    code_version="text-1",
)
CHUNKS = ChunkOutput(
    key="files/a.pdf",
    source_name="src",
    version="2026-11-24T10:15:00Z",
    fingerprint="1a2b3c4d",
    code_version="chunk-1",
    chunked_at="2026-12-16T10:00:00+00:00",
    chunks=[{"id_": "aws::1:2:3", "text": "Hello."}],
)
PROPOSITIONS = PropositionsOutput(
    key="files/a.pdf",
    source_name="src",
    version="2026-11-24T10:15:00Z",
    fingerprint="1a2b3c4d",
    code_version="prop-1",
    proposed_at="2026-12-18T10:00:00+00:00",
    chunks=[{"id_": "aws::1:2:3", "metadata": {"aws::graph::propositions": ["Hello."]}}],
)


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(Bucket="out", CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        yield client


class TestReadOutputJson:
    def test_reads_a_local_file(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text(json.dumps({"a": 1}))

        assert read_output_json(str(path)) == {"a": 1}

    def test_a_missing_local_file(self, tmp_path):
        with pytest.raises(OutputMissingError):
            read_output_json(str(tmp_path / "none.json"))

    def test_reads_from_s3(self, s3):
        s3.put_object(Bucket="out", Key="src/a.json", Body=json.dumps({"a": 1}))

        assert read_output_json("s3://out/src/a.json", s3) == {"a": 1}

    def test_a_missing_s3_object(self, s3):
        with pytest.raises(OutputMissingError):
            read_output_json("s3://out/src/none.json", s3)

    def test_other_s3_errors_are_not_hidden(self, s3):
        with pytest.raises(ClientError):
            read_output_json("s3://no-such-bucket/key.json", s3)

    def test_an_s3_location_needs_a_client(self):
        with pytest.raises(ValueError, match="S3 client"):
            read_output_json("s3://out/src/a.json")


class TestStageReaders:
    def test_reads_a_text_output(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text(json.dumps(asdict(TEXT)))

        assert read_text_output(str(path)) == TEXT

    def test_reads_a_chunk_output(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text(json.dumps(asdict(CHUNKS)))

        assert read_chunk_output(str(path)) == CHUNKS

    def test_a_chunk_output_is_read_from_s3(self, s3):
        s3.put_object(Bucket="out", Key="src/files/a.pdf.json", Body=json.dumps(asdict(CHUNKS)))

        assert read_chunk_output("s3://out/src/files/a.pdf.json", s3) == CHUNKS

    def test_reads_a_propositions_output(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text(json.dumps(asdict(PROPOSITIONS)))

        assert read_propositions_output(str(path)) == PROPOSITIONS
