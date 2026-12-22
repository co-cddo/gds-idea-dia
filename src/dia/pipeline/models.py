"""Output models for the extraction pipeline.

Each stage of the pipeline has its own output shape. These are the typed
contracts — the runner builds one of these per document, then hands it to
an OutputWriter (which just serialises whatever dict it's given).
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class TextExtractionOutput:
    """The JSON document written by Stage 1 for each successfully processed document.

    Written to `{source_name}/{key}.json` via an OutputWriter. `metadata` is
    always present (empty dict if no metadata provider was configured, or no
    match was found for this document) — downstream consumers get a
    consistent schema regardless of source.
    """

    key: str
    source_name: str
    content_type: str
    version: str
    text: str
    chars: int
    metadata: dict
    extracted_at: str
    code_version: str


@dataclass(frozen=True)
class ChunkOutput:
    """The JSON document written by the chunk stage for each chunked document.

    Written to `{source_name}/{key}.json` via an OutputWriter. `chunks` holds
    `TextNode.to_dict()` payloads, the format the graphrag-toolkit's batch extractors
    read back with `TextNode.from_json`. `fingerprint` is `ChunkingConfig.fingerprint`
    of the settings that made the chunks, so a later change of settings can be seen.
    """

    key: str
    source_name: str
    version: str
    fingerprint: str
    code_version: str
    chunked_at: str
    chunks: list[dict]


@dataclass(frozen=True)
class PropositionsOutput:
    """The JSON document written by the propositions stage for each document.

    Written to `{source_name}/{key}.json` via an OutputWriter. `chunks` are the chunk stage's
    `TextNode.to_dict()` payloads, each with its propositions (a list of text) under
    `metadata["aws::graph::propositions"]`, which is where the topics stage reads them.
    `fingerprint` is `ExtractionConfig.fingerprint` of the model, settings and prompt that made them.
    """

    key: str
    source_name: str
    version: str
    fingerprint: str
    code_version: str
    proposed_at: str
    chunks: list[dict]


@dataclass(frozen=True)
class TopicsOutput:
    """The JSON document written by the topics stage for each document.

    Written to `{source_name}/{key}.json` via an OutputWriter. `chunks` are the propositions stage's
    `TextNode.to_dict()` payloads, each now also holding its topics, entities and facts (a `TopicCollection`
    as a dict) under `metadata["aws::graph::topics"]`, which is where the validate and load stages read them.
    `fingerprint` is `ExtractionConfig.fingerprint` of the model, settings, prompt and entity classifications
    that made them.
    """

    key: str
    source_name: str
    version: str
    fingerprint: str
    code_version: str
    topics_extracted_at: str
    chunks: list[dict]
