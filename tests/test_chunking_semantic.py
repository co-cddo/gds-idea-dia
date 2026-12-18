"""Tests for dia.chunking.semantic."""

import hashlib
import math

import pytest
from llama_index.core.base.embeddings.base import BaseEmbedding
from llama_index.core.node_parser import SentenceSplitter
from llama_index.core.node_parser.text.semantic_splitter import SemanticSplitterNodeParser
from llama_index.core.schema import Document

from dia.chunking.semantic import build_windows, replay
from dia.config import ChunkingConfig

SENTENCES = [
    "The programme will cost £4m. ",
    "Funding comes from the 2025 settlement. ",
    "Costs are split over three years. ",
    "The supplier is Acme Ltd. ",
    "Acme won the framework in 2023. ",
    "Delivery starts in April.",
]
TEXT = "".join(SENTENCES)
ONE_NEIGHBOUR = ChunkingConfig(semantic_buffer_size=1, semantic_breakpoint_threshold=97)


def _vectors_with_distances(distances: list[float]) -> list[list[float]]:
    """Unit vectors in 2D whose neighbours are `distances` apart (1 - cosine)."""
    angle = 0.0
    vectors = [[1.0, 0.0]]
    for distance in distances:
        angle += math.acos(1 - distance)
        vectors.append([math.cos(angle), math.sin(angle)])
    return vectors


def _hash_vector(text: str) -> list[float]:
    return [b / 255 for b in hashlib.sha256(text.encode()).digest()[:16]]


class _HashEmbedding(BaseEmbedding):
    """Offline stand-in for a real model: the same text always gives the same vector."""

    def _get_query_embedding(self, query):
        return _hash_vector(query)

    def _get_text_embedding(self, text):
        return _hash_vector(text)

    async def _aget_query_embedding(self, query):
        return _hash_vector(query)

    async def _aget_text_embedding(self, text):
        return _hash_vector(text)


def test_windows_are_each_sentence_with_its_neighbours():
    split = build_windows(TEXT, ONE_NEIGHBOUR)

    s = SENTENCES
    assert split.windows == [
        s[0] + s[1],
        s[0] + s[1] + s[2],
        s[1] + s[2] + s[3],
        s[2] + s[3] + s[4],
        s[3] + s[4] + s[5],
        s[4] + s[5],
    ]


def test_replay_cuts_where_the_distance_is_above_the_percentile():
    split = build_windows(TEXT, ONE_NEIGHBOUR)
    vectors = _vectors_with_distances([0.05, 0.08, 0.30, 0.07, 0.06])

    chunks = replay(split, vectors, ONE_NEIGHBOUR)

    assert chunks == [SENTENCES[0] + SENTENCES[1] + SENTENCES[2], "".join(SENTENCES[3:])]


def test_replay_without_a_clear_break_still_returns_the_whole_text():
    split = build_windows(TEXT, ONE_NEIGHBOUR)
    vectors = [[1.0, 0.0]] * 6

    assert "".join(replay(split, vectors, ONE_NEIGHBOUR)) == TEXT


def test_replay_can_run_again_with_other_vectors():
    split = build_windows(TEXT, ONE_NEIGHBOUR)
    first = replay(split, _vectors_with_distances([0.05, 0.08, 0.30, 0.07, 0.06]), ONE_NEIGHBOUR)
    second = replay(split, _vectors_with_distances([0.30, 0.05, 0.05, 0.05, 0.05]), ONE_NEIGHBOUR)
    again = replay(split, _vectors_with_distances([0.05, 0.08, 0.30, 0.07, 0.06]), ONE_NEIGHBOUR)

    assert first == again
    assert second[0] == SENTENCES[0]


def test_a_wrong_number_of_vectors_is_an_error():
    split = build_windows(TEXT, ONE_NEIGHBOUR)

    with pytest.raises(ValueError, match="expected 6 vectors, got 5"):
        replay(split, [[1.0, 0.0]] * 5, ONE_NEIGHBOUR)


@pytest.mark.parametrize("text", ["", "   \n "])
def test_text_with_nothing_in_it_has_no_windows_and_no_chunks(text):
    split = build_windows(text, ONE_NEIGHBOUR)

    assert split.windows == []
    assert replay(split, [], ONE_NEIGHBOUR) == []


def test_matches_llama_index_two_stage_splitting_over_several_pieces():
    # A small piece size makes the first stage cut the text into several pieces,
    # so this covers the piece boundaries as well as the semantic cuts.
    config = ChunkingConfig(
        sentence_chunk_size=60,
        sentence_chunk_overlap=10,
        semantic_buffer_size=2,
        semantic_breakpoint_threshold=80,
    )
    text = " ".join(f"Sentence number {i} says something about topic {i % 7}." for i in range(120))

    expected_pieces = SentenceSplitter(chunk_size=60, chunk_overlap=10)([Document(text=text)])
    assert len(expected_pieces) > 3
    semantic = SemanticSplitterNodeParser(
        embed_model=_HashEmbedding(), buffer_size=2, breakpoint_percentile_threshold=80
    )
    expected = [node.text for node in semantic(expected_pieces)]

    split = build_windows(text, config)
    chunks = replay(split, [_hash_vector(w) for w in split.windows], config)

    assert chunks == expected
    assert len(chunks) > len(expected_pieces)


def test_the_splitter_cannot_be_used_to_embed():
    from dia.chunking.semantic import _semantic_splitter

    with pytest.raises(RuntimeError, match="embeddings come from the caller"):
        _semantic_splitter(ONE_NEIGHBOUR).embed_model.get_text_embedding("anything")


def test_without_semantic_splitting_the_pieces_are_the_chunks_and_nothing_is_embedded():
    config = ChunkingConfig(sentence_chunk_size=30, sentence_chunk_overlap=5, use_semantic_splitting=False)
    text = " ".join(f"Sentence number {i} says something." for i in range(20))

    split = build_windows(text, config)
    chunks = replay(split, [], config)

    assert split.windows == []
    assert chunks == SentenceSplitter(chunk_size=30, chunk_overlap=5).split_text(text)
    assert len(chunks) > 3


def test_without_semantic_splitting_vectors_are_not_expected():
    config = ChunkingConfig(use_semantic_splitting=False)

    with pytest.raises(ValueError, match="expected 0 vectors, got 1"):
        replay(build_windows(TEXT, config), [[1.0]], config)
