"""Tests for dia.chunking.nodes."""

import json

import pytest
from graphrag_toolkit.lexical_graph.versioning import VERSION_INDEPENDENT_ID_FIELDS, VERSIONING_METADATA_KEYS
from llama_index.core.schema import NodeRelationship, TextNode

from dia.chunking.nodes import build_chunks
from dia.pipeline.models import TextExtractionOutput

TEXTS = ["The programme will cost £4m. ", "The supplier is Acme Ltd."]


def _output(**changes) -> TextExtractionOutput:
    fields = {
        "key": "files/HMRC case.pdf",
        "source_name": "gats_business_cases",
        "content_type": "application/pdf",
        "version": "2026-11-24T10:15:00Z",
        "text": "".join(TEXTS),
        "chars": 55,
        "metadata": {"department_name": "HMRC", "date": "2026-11-24"},
        "extracted_at": "2026-12-04T09:00:00+00:00",
        "code_version": "abc123",
    }
    return TextExtractionOutput(**{**fields, **changes})


def test_chunks_have_toolkit_ids_and_the_documents_id_as_source():
    nodes = build_chunks(_output(), TEXTS)

    source_ids = {n.relationships[NodeRelationship.SOURCE].node_id for n in nodes}
    assert len(source_ids) == 1
    (source_id,) = source_ids
    assert source_id.startswith("aws::")
    assert [n.text for n in nodes] == TEXTS
    for node in nodes:
        assert node.id_.startswith(source_id + ":")
    assert nodes[0].id_ != nodes[1].id_


def test_the_same_input_gives_the_same_ids():
    first = build_chunks(_output(), TEXTS)
    again = build_chunks(_output(), TEXTS)

    assert [n.id_ for n in first] == [n.id_ for n in again]


def test_extracting_the_same_text_again_does_not_change_ids():
    first = build_chunks(_output(), TEXTS)
    again = build_chunks(_output(extracted_at="2027-01-01T00:00:00+00:00", code_version="def456"), TEXTS)

    assert [n.id_ for n in first] == [n.id_ for n in again]


@pytest.mark.parametrize(
    "change",
    [
        {"text": "Different text."},
        {"metadata": {"department_name": "DfE", "date": "2026-11-24"}},
        {"version": "2026-12-01T00:00:00Z"},
    ],
)
def test_changed_text_metadata_or_version_gives_new_ids(change):
    first = build_chunks(_output(), TEXTS)
    changed = build_chunks(_output(**change), TEXTS)

    assert not {n.id_ for n in first} & {n.id_ for n in changed}


def test_different_chunk_text_gives_a_different_id():
    first = build_chunks(_output(), TEXTS)
    changed = build_chunks(_output(), [TEXTS[0], "Another chunk."])

    assert first[0].id_ == changed[0].id_
    assert first[1].id_ != changed[1].id_


def test_metadata_has_content_and_bookkeeping_and_versioning():
    (node,) = build_chunks(_output(), TEXTS[:1])

    assert node.metadata["department_name"] == "HMRC"
    assert node.metadata["date"] == "2026-11-24"
    assert node.metadata["key"] == "files/HMRC case.pdf"
    assert node.metadata["version"] == "2026-11-24T10:15:00Z"
    assert node.metadata[VERSION_INDEPENDENT_ID_FIELDS] == ["key"]
    assert "extracted_at" not in node.metadata
    assert "code_version" not in node.metadata


def test_the_llm_and_embeddings_see_content_only():
    (node,) = build_chunks(_output(), TEXTS[:1])

    seen_by_llm = node.get_content(metadata_mode="llm")
    seen_by_embedding = node.get_content(metadata_mode="embed")

    for seen in (seen_by_llm, seen_by_embedding):
        assert "department_name: HMRC" in seen
        assert "date: 2026-11-24" in seen
        assert "files/HMRC case.pdf" not in seen
        assert "gats_business_cases" not in seen
        assert "application/pdf" not in seen
        assert "2026-11-24T10:15:00Z" not in seen
        assert not any(key in seen for key in VERSIONING_METADATA_KEYS)


def test_nodes_do_not_share_their_metadata():
    first, second = build_chunks(_output(), TEXTS)

    first.metadata["department_name"] = "changed"

    assert second.metadata["department_name"] == "HMRC"


def test_a_repeated_chunk_is_kept_once():
    nodes = build_chunks(_output(), [TEXTS[0], TEXTS[1], TEXTS[0]])

    assert [n.text for n in nodes] == TEXTS


def test_no_chunks_gives_no_nodes():
    assert build_chunks(_output(), []) == []


def test_nodes_survive_the_json_round_trip_the_toolkits_extractors_use():
    (node,) = build_chunks(_output(), TEXTS[:1])

    again = TextNode.from_json(json.dumps(node.to_dict()))

    assert again.id_ == node.id_
    assert again.metadata == node.metadata
    assert again.excluded_llm_metadata_keys == node.excluded_llm_metadata_keys
    assert again.relationships[NodeRelationship.SOURCE].node_id == node.relationships[NodeRelationship.SOURCE].node_id
