"""Chunk texts into graph-ready nodes: toolkit IDs, metadata and versioning.

The IDs are the graphrag-toolkit's own (`aws::<hash>:<hash>` for the document,
`<document id>:<hash>` for a chunk), made by its `IdRewriter` the same way its own
extraction does. They come from the text and the metadata, so the same input gives
the same IDs on every run, and the load stage needs no ID migration.
"""

from collections.abc import Sequence

from graphrag_toolkit.lexical_graph.indexing.extract.id_rewriter import IdRewriter
from graphrag_toolkit.lexical_graph.indexing.id_generator import IdGenerator
from graphrag_toolkit.lexical_graph.versioning import VERSIONING_METADATA_KEYS, add_versioning_info
from llama_index.core.schema import Document, NodeRelationship, RelatedNodeInfo, TextNode

from dia.pipeline.models import TextExtractionOutput

# Traceability back to the source document: not content, so hidden from the LLM and
# the embeddings. `extracted_at` and `code_version` are left out of the metadata
# altogether, so extracting unchanged text again does not change any ID.
BOOKKEEPING_METADATA_KEYS = ["key", "source_name", "content_type", "version"]

# What identifies a document across its versions: a new version of the same `key`
# supersedes the old one in the graph.
VERSION_INDEPENDENT_ID_FIELDS = ["key"]


def build_chunks(output: TextExtractionOutput, chunk_texts: Sequence[str]) -> list[TextNode]:
    """Turn a document's chunk texts into nodes with toolkit IDs.

    Each node carries the text output's metadata (department, date and so on, visible
    to the LLM and embeddings), the bookkeeping keys (hidden), and a `SOURCE`
    relationship to the document's own ID. A chunk with the same text as an earlier
    chunk of the same document has the same ID, so it is dropped.

    Args:
        output: The text stage's output for the document.
        chunk_texts: The chunk texts, from `dia.chunking.semantic.replay`.

    Returns:
        The chunk nodes, in document order.
    """
    metadata = {
        **output.metadata,
        "key": output.key,
        "source_name": output.source_name,
        "content_type": output.content_type,
        "version": output.version,
    }
    add_versioning_info(metadata, id_fields=VERSION_INDEPENDENT_ID_FIELDS)
    hidden = [*BOOKKEEPING_METADATA_KEYS, *VERSIONING_METADATA_KEYS]

    rewriter: IdRewriter = IdRewriter(id_generator=IdGenerator())
    (document,) = rewriter([Document(doc_id=output.key, text=output.text, metadata=dict(metadata))])
    source: RelatedNodeInfo = document.as_related_node_info()

    nodes = [
        TextNode(
            text=text,
            metadata=dict(metadata),
            excluded_llm_metadata_keys=list(hidden),
            excluded_embed_metadata_keys=list(hidden),
            relationships={NodeRelationship.SOURCE: source},
        )
        for text in chunk_texts
    ]
    unique: dict[str, TextNode] = {}
    for node in rewriter(nodes):
        unique.setdefault(node.id_, node)
    return list(unique.values())
