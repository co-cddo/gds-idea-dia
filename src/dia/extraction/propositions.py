"""Turn each chunk into propositions: short, self-contained statements, one per line.

Uses the graphrag-toolkit's own on-demand extractor and prompt, so the batch jobs of a later step ask
the model the same thing. A `PropositionExtractor` takes a document's chunk nodes and gives back one list of
propositions per chunk, in order. The first line of a chunk's answer is a title, and stays first.

A text the model rejects as invalid (for example one over its input limit) raises
`DocumentExtractionError`, which fails the document the chunk came from. Anything else that goes wrong
(an expired login, no permission, throttling that outlasted the retries) is raised as it is and stops
the run.
"""

from collections.abc import Sequence

from botocore.exceptions import ClientError
from graphrag_toolkit.lexical_graph.errors import ModelError
from graphrag_toolkit.lexical_graph.indexing.constants import PROPOSITIONS_KEY
from graphrag_toolkit.lexical_graph.indexing.extract import LLMPropositionExtractor
from graphrag_toolkit.lexical_graph.indexing.prompts import EXTRACT_PROPOSITIONS_PROMPT
from graphrag_toolkit.lexical_graph.utils.llm_cache import LLMCache
from llama_index.core.llms import LLM
from llama_index.core.schema import TextNode

from dia.config import ExtractionConfig

PROMPT_TEMPLATE = EXTRACT_PROPOSITIONS_PROMPT
"""The prompt sent for each chunk. It has `{text}` and `{source_info}`. `ExtractionConfig.fingerprint` hashes it."""

PROPOSITIONS_METADATA_KEY = PROPOSITIONS_KEY
"""Where a chunk's propositions are kept in its metadata: the key the topics stage and the toolkit read."""


# For `--estimate`, all rough and none measured on this code. Characters per token and the exchange rate are
# shared with the chunk estimate. The prices are Claude Sonnet on demand, from the published list price (check
# them against the Bedrock pricing page). The output share is a guess: the answer is a title and a list of short
# statements, so it is shorter than the chunk, but nobody has measured by how much. The first real run replaces it.
INPUT_PRICE_PER_1000_TOKENS_USD = 0.003
OUTPUT_PRICE_PER_1000_TOKENS_USD = 0.015
OUTPUT_TOKENS_PER_INPUT_TOKEN = 0.3


class DocumentExtractionError(Exception):
    """The model rejects a chunk's text as invalid, for example because it is over the input limit."""


def _client_error(error: BaseException) -> ClientError | None:
    """The Bedrock error behind `error`, if any. The toolkit wraps what the model raises in a `ModelError`."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, ClientError):
            return cause
        cause = cause.__cause__
    return None


class PropositionExtractor:
    """Asks the model for propositions, a few chunks at a time.

    Args:
        llm: The model, from `dia.extraction.llm.build_llm`.
        config: The extraction settings. `extraction_num_threads_per_worker` chunks are asked at once, and
            `enable_cache` keeps each answer in `./cache/llm/`, so asking again costs nothing.
        prompt_template: The prompt. It is part of `fingerprint`.
    """

    def __init__(self, *, llm: LLM, config: ExtractionConfig, prompt_template: str = PROMPT_TEMPLATE) -> None:
        self._fingerprint: str = config.fingerprint(prompt_template)
        self._extractor = LLMPropositionExtractor(
            llm=LLMCache(llm=llm, enable_cache=config.enable_cache),
            prompt_template=prompt_template,
            num_workers=config.extraction_num_threads_per_worker,
        )

    @property
    def fingerprint(self) -> str:
        """`ExtractionConfig.fingerprint` of the model settings and the prompt this extractor uses."""
        return self._fingerprint

    def __call__(self, nodes: Sequence[TextNode]) -> list[list[str]]:
        """The propositions of each chunk, in the order of `nodes`. No nodes means no call.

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
            behind = _client_error(error)
            if behind is not None and behind.response.get("Error", {}).get("Code") == "ValidationException":
                raise DocumentExtractionError(behind.response["Error"].get("Message", "invalid input")) from error
            raise
        if len(results) != len(nodes):
            raise RuntimeError(f"the extractor gave {len(results)} results for {len(nodes)} chunks")
        return [result[PROPOSITIONS_METADATA_KEY] for result in results]
