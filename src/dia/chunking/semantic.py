"""Semantic splitting in two halves, with the embedding step left to the caller.

llama_index's `SemanticSplitterNodeParser` embeds every sentence window in the
middle of splitting. Here that is cut in two, so the embeddings can come from
anywhere (on-demand calls, or one Bedrock batch job for many documents):

    build_windows(text, config)         the text to embed. Local, no network.
    replay(split, vectors, config)  the chunks, given one vector per window. Local.

It calls the splitter's private `_build_sentence_groups`,
`_calculate_distances_between_sentence_groups` and `_build_node_chunks`. A parity
test checks the result equals the standard splitter's, so a llama_index upgrade
that changes them fails a test.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache

from llama_index.core.base.embeddings.base import BaseEmbedding
from llama_index.core.node_parser import SentenceSplitter
from llama_index.core.node_parser.text.semantic_splitter import (
    SemanticSplitterNodeParser,
    SentenceCombination,
)

from dia.config import ChunkingConfig


@dataclass(frozen=True)
class WindowedText:
    """A document's text, split into pieces and (if semantic) sentence windows.

    Attributes:
        pieces: The text of each piece: a slice small enough for the embedding model.
        groups: The sentence windows of each piece, in order. Empty when the settings
            turn semantic splitting off, so there is nothing to embed.
    """

    pieces: list[str]
    groups: list[list[SentenceCombination]]

    @property
    def windows(self) -> list[str]:
        """The text of every window, in the order `replay` expects its vectors."""
        return [s["combined_sentence"] for group in self.groups for s in group]


class _SimilarityOnly(BaseEmbedding):
    """Stands in for the embedding model the splitter insists on having.

    The splitter is only asked for `similarity`, which is local cosine maths.
    Anything that asks it to embed raises, so a llama_index change that starts
    embedding inside the steps we call fails loudly and not with wrong cuts.
    """

    def _no_embedding(self, *args, **kwargs):
        raise RuntimeError("embeddings come from the caller of replay, not the splitter")

    _get_query_embedding = _get_text_embedding = _no_embedding

    async def _aget_query_embedding(self, *args, **kwargs):
        self._no_embedding()

    async def _aget_text_embedding(self, *args, **kwargs):
        self._no_embedding()


@cache
def _sentence_splitter(config: ChunkingConfig) -> SentenceSplitter:
    """The first-stage splitter for `config`, built once and reused for every document.

    Only the stage's own thread calls it; the embedding threads never do.
    """
    return SentenceSplitter(
        chunk_size=config.sentence_chunk_size,
        chunk_overlap=config.sentence_chunk_overlap,
    )


@cache
def _semantic_splitter(config: ChunkingConfig) -> SemanticSplitterNodeParser:
    """The semantic splitter for `config`, built once and reused for every document.

    It never embeds: `replay` gives it the vectors.
    """
    return SemanticSplitterNodeParser(
        embed_model=_SimilarityOnly(),
        buffer_size=config.semantic_buffer_size,
        breakpoint_percentile_threshold=config.semantic_breakpoint_threshold,
    )


def build_windows(text: str, config: ChunkingConfig) -> WindowedText:
    """Split `text` into pieces, and each piece into sentence windows.

    A window is one sentence plus `semantic_buffer_size` neighbours on each side.
    With `use_semantic_splitting` off there are no windows: the pieces are the chunks.

    Args:
        text: The document's extracted text.
        config: The chunking settings.

    Returns:
        The windows to embed, in `WindowedText.windows`.
    """
    pieces: list[str] = _sentence_splitter(config).split_text(text)
    if not config.use_semantic_splitting:
        return WindowedText(pieces=pieces, groups=[])
    splitter: SemanticSplitterNodeParser = _semantic_splitter(config)
    groups: list[list[SentenceCombination]] = [
        splitter._build_sentence_groups(splitter.sentence_splitter(piece)) for piece in pieces
    ]
    return WindowedText(pieces=pieces, groups=groups)


def replay(split: WindowedText, vectors: Sequence[Sequence[float]], config: ChunkingConfig) -> list[str]:
    """Cut the text into chunks, given the embedding of each window.

    Without semantic splitting the pieces are returned as they are. Otherwise, within
    a piece, a cut goes wherever the distance between two neighbouring
    windows is above the `semantic_breakpoint_threshold` percentile. Chunks with no
    text are dropped.

    Args:
        split: The result of `windows`.
        vectors: One embedding per window, in the order of `split.windows`.
        config: The chunking settings used for `windows`.

    Returns:
        The chunk texts, in document order.

    Raises:
        ValueError: There is not exactly one vector per window.
    """
    expected: int = len(split.windows)
    if len(vectors) != expected:
        raise ValueError(f"expected {expected} vectors, got {len(vectors)}")

    if not config.use_semantic_splitting:
        return [p for p in split.pieces if p.strip()]

    splitter: SemanticSplitterNodeParser = _semantic_splitter(config)
    chunks: list[str] = []
    start = 0
    for piece in split.groups:
        # Work on copies: `split` must stay usable (for example to replay again with
        # other vectors), and the splitter's own steps want the vectors in the dicts.
        sentences: list[SentenceCombination] = [
            {**s, "combined_sentence_embedding": list(vectors[start + i])} for i, s in enumerate(piece)
        ]
        start += len(piece)
        distances: list[float] = splitter._calculate_distances_between_sentence_groups(sentences)
        chunks.extend(splitter._build_node_chunks(sentences, distances))
    return [c for c in chunks if c.strip()]
