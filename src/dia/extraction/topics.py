"""Turn each chunk's propositions into topics, entities and facts, ready for the graph.

Uses the graphrag-toolkit's own on-demand `TopicExtractor` and its parser, so a later batch job asks the
model the same thing and the result has the shape its build step reads. It reads the chunk's propositions
(`aws::graph::propositions`), and falls back to the chunk's own text when there are none. A `Topicer` takes
a document's chunk nodes and gives back one topic collection per chunk, in order, as the dict the toolkit
keeps under `aws::graph::topics`.

A text the model rejects as invalid raises `DocumentExtractionError`, which fails the document the chunk
came from. Anything else that goes wrong is raised as it is and stops the run.
"""

from collections.abc import Sequence
from typing import Any

from graphrag_toolkit.lexical_graph.errors import ModelError
from graphrag_toolkit.lexical_graph.indexing.constants import PROPOSITIONS_KEY, TOPICS_KEY
from graphrag_toolkit.lexical_graph.indexing.extract import TopicExtractor, default_preferred_values
from graphrag_toolkit.lexical_graph.indexing.utils.topic_utils import format_list, format_text, parse_extracted_topics
from graphrag_toolkit.lexical_graph.utils.llm_cache import LLMCache
from llama_index.core import PromptTemplate
from llama_index.core.llms import LLM
from llama_index.core.schema import TextNode

from dia.config import ExtractionConfig
from dia.extraction.errors import rejected_as_invalid
from dia.pipeline.graph_extraction_prompts import TOPIC_EXTRACTION_PROMPT

PROMPT_TEMPLATE = TOPIC_EXTRACTION_PROMPT
"""The prompt sent for each chunk. It has `{text}`, `{preferred_topics}` and `{preferred_entity_classifications}`.
It keeps the toolkit's response format, so the toolkit's parser reads the answer."""

TOPICS_METADATA_KEY = TOPICS_KEY
"""Where a chunk's topics are kept in its metadata: the key the validate and load stages and the toolkit read."""

OUTPUT_TOKENS_PER_INPUT_TOKEN = 1.0
"""For `--estimate`: a guess. The answer lists topics, entities and relationships, so it may be as long as the
propositions it reads, but nobody has measured it. The first real run replaces it."""


class Topicer:
    """Asks the model for topics, a few chunks at a time.

    Args:
        llm: The model, from `dia.extraction.llm.build_llm`.
        config: The extraction settings. `extraction_num_threads_per_worker` chunks are asked at once, and
            `enable_cache` keeps each answer in `./cache/llm/`, so asking again costs nothing.
        entity_classifications: The classifications the prompt tells the model to prefer, usually
            `DocumentType.entity_classifications`.
        prompt_template: The prompt. It is part of `fingerprint`.
    """

    def __init__(
        self,
        llm: LLM,
        config: ExtractionConfig,
        entity_classifications: Sequence[str],
        prompt_template: str = PROMPT_TEMPLATE,
    ) -> None:
        self._prompt_template: str = prompt_template
        self._classifications: list[str] = list(entity_classifications)
        self._fingerprint: str = config.fingerprint(prompt_template, *entity_classifications)
        self._extractor = TopicExtractor(
            llm=LLMCache(llm=llm, enable_cache=config.enable_cache),
            prompt_template=prompt_template,
            source_metadata_field=PROPOSITIONS_KEY,
            num_workers=config.extraction_num_threads_per_worker,
            entity_classification_provider=default_preferred_values(list(entity_classifications)),
        )

    @property
    def fingerprint(self) -> str:
        """`ExtractionConfig.fingerprint` of the model settings, the prompt and the classifications."""
        return self._fingerprint

    def render(self, node: TextNode) -> str:
        """The complete prompt for one chunk: what the on-demand path sends, so a batch job asks the same thing.

        The toolkit fills `{text}` with the chunk's propositions (its own text when it has none), and
        `{preferred_entity_classifications}` with the classifications, one per line. There are no preferred topics.
        """
        text: str = format_text(node.metadata.get(PROPOSITIONS_KEY) or node.text)
        return PromptTemplate(self._prompt_template).format(
            text=text,
            preferred_entity_classifications=format_list(self._classifications),
            preferred_topics=format_list([]),
        )

    @staticmethod
    def parse(answer: str) -> dict[str, Any]:
        """The topic collection in a model's answer, as the dict the toolkit keeps under `aws::graph::topics`.

        Lines the toolkit's parser cannot read are dropped, so an answer with none it can read has no topics.
        """
        collection, _ = parse_extracted_topics(answer)
        return collection.model_dump()

    @staticmethod
    def count(collection: dict[str, Any]) -> int:
        """How many topics a parsed answer holds."""
        return len(collection.get("topics", []))

    def __call__(self, nodes: Sequence[TextNode]) -> list[dict[str, Any]]:
        """The topic collection of each chunk, in the order of `nodes`. No nodes means no call.

        Raises:
            DocumentExtractionError: The model rejects a chunk's text as invalid.
            graphrag_toolkit.lexical_graph.errors.ModelError: Any other model error, such as throttling that
                outlasted the retries, no permission or an expired login.
        """
        if not nodes:
            return []
        try:
            results = self._extractor.extract(list(nodes))
        except ModelError as error:
            rejected = rejected_as_invalid(error)
            if rejected is not None:
                raise rejected from error
            raise
        if len(results) != len(nodes):
            raise RuntimeError(f"the extractor gave {len(results)} results for {len(nodes)} chunks")
        return [result[TOPICS_METADATA_KEY] for result in results]
