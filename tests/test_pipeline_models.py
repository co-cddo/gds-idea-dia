"""Tests for dia.pipeline.models — TextExtractionOutput."""

from dataclasses import asdict

import pytest

from dia.pipeline.models import ChunkOutput, TextExtractionOutput


def test_creates_with_all_fields():
    output = TextExtractionOutput(
        key="docs/report.pdf",
        source_name="gats-business-cases",
        content_type="application/pdf",
        version="etag-abc123",
        text="extracted text",
        chars=14,
        metadata={"department": "Home Office"},
        extracted_at="2026-07-23T10:00:00+00:00",
        code_version="0.1.18",
    )

    assert output.key == "docs/report.pdf"
    assert output.chars == 14
    assert output.metadata == {"department": "Home Office"}


def test_is_frozen():
    output = TextExtractionOutput(
        key="a.pdf",
        source_name="source",
        content_type="application/pdf",
        version="v1",
        text="text",
        chars=4,
        metadata={},
        extracted_at="2026-07-23T10:00:00+00:00",
        code_version="0.1.18",
    )

    with pytest.raises(AttributeError):
        output.chars = 100


def test_asdict_produces_plain_dict():
    output = TextExtractionOutput(
        key="a.pdf",
        source_name="source",
        content_type="application/pdf",
        version="v1",
        text="text",
        chars=4,
        metadata={"department": "HMRC"},
        extracted_at="2026-07-23T10:00:00+00:00",
        code_version="0.1.18",
    )

    result = asdict(output)

    assert result == {
        "key": "a.pdf",
        "source_name": "source",
        "content_type": "application/pdf",
        "version": "v1",
        "text": "text",
        "chars": 4,
        "metadata": {"department": "HMRC"},
        "extracted_at": "2026-07-23T10:00:00+00:00",
        "code_version": "0.1.18",
    }


def test_empty_metadata_dict_allowed():
    output = TextExtractionOutput(
        key="a.pdf",
        source_name="source",
        content_type="application/pdf",
        version="v1",
        text="text",
        chars=4,
        metadata={},
        extracted_at="2026-07-23T10:00:00+00:00",
        code_version="0.1.18",
    )

    assert output.metadata == {}


def test_chunk_output_is_a_frozen_plain_record():
    output = ChunkOutput(
        key="files/a.pdf",
        source_name="source",
        version="v1",
        fingerprint="1a2b3c4d",
        code_version="0.1.18",
        chunked_at="2026-12-16T10:00:00+00:00",
        chunks=[{"id_": "aws::1:2:3", "text": "Hello."}],
    )

    assert asdict(output)["chunks"] == [{"id_": "aws::1:2:3", "text": "Hello."}]
    with pytest.raises(AttributeError):
        output.fingerprint = "other"


def test_propositions_output_is_a_frozen_plain_record():
    from dia.pipeline.models import PropositionsOutput

    output = PropositionsOutput(
        key="files/a.pdf",
        source_name="source",
        version="v1",
        fingerprint="1a2b3c4d",
        code_version="0.1.18",
        proposed_at="2026-12-18T10:00:00+00:00",
        chunks=[{"id_": "aws::1:2:3", "metadata": {"aws::graph::propositions": ["Hello."]}}],
    )

    assert asdict(output)["chunks"][0]["metadata"] == {"aws::graph::propositions": ["Hello."]}
    with pytest.raises(AttributeError):
        output.fingerprint = "other"


def test_topics_output_is_a_frozen_plain_record():
    from dia.pipeline.models import TopicsOutput

    output = TopicsOutput(
        key="files/a.pdf",
        source_name="source",
        version="v1",
        fingerprint="1a2b3c4d",
        code_version="0.1.18",
        topics_extracted_at="2026-12-18T10:00:00+00:00",
        chunks=[{"id_": "aws::1:2:3", "metadata": {"aws::graph::topics": {"topics": []}}}],
    )

    assert asdict(output)["chunks"][0]["metadata"] == {"aws::graph::topics": {"topics": []}}
    with pytest.raises(AttributeError):
        output.fingerprint = "other"
