"""Global extraction configuration and chunking strategies.

ExtractionConfig holds infrastructure/runtime settings (model, batch size, workers)
that don't vary per source or document type — they vary per deployment.

ChunkingConfig holds the text splitting strategy. Per-document-type chunking is
derived from DocumentType, not configured globally.
"""

import hashlib
from typing import Literal

from pydantic import BaseModel, Field

ApprovedModel = Literal[
    "eu.anthropic.claude-sonnet-4-6",
    "anthropic.claude-sonnet-4-5-20250929-v1:0",
    "eu.anthropic.claude-opus-5",
]

MODELS_WITHOUT_TEMPERATURE: frozenset[str] = frozenset({"eu.anthropic.claude-opus-5"})
"""Approved models that ignore a temperature: llama_index leaves it out of the request. A test checks this list
against llama_index, so an upgrade that changes it fails."""

MODELS_THINKING_BY_DEFAULT: frozenset[str] = frozenset({"eu.anthropic.claude-opus-5"})
"""Approved models that think before answering unless told not to (AWS model card). The thinking is billed as
output, and extraction needs none, so `dia.extraction.llm.build_llm` turns it off."""


class ChunkingConfig(BaseModel, frozen=True):
    """Chunking strategy for a document type.

    Determines how extracted text is split before graph extraction.
    Derived from DocumentType — long documents (business cases, SR bids)
    use full 2-stage splitting; short documents (contracts) use sentence
    splitting only.
    """

    sentence_chunk_size: int = Field(default=7900, gt=0)
    sentence_chunk_overlap: int = Field(default=100, ge=0)
    use_semantic_splitting: bool = True
    semantic_buffer_size: int = Field(default=3, gt=0)
    semantic_breakpoint_threshold: int = Field(default=97, gt=0, le=100)

    def fingerprint(self, embeddings_model: str) -> str:
        """A short, stable hash of everything that decides where chunks are cut.

        Args:
            embeddings_model: The model that embeds the sentence windows.

        Returns:
            Eight hex characters. The same settings always give the same value.
        """
        canonical = self.model_dump_json() + "|" + embeddings_model
        return hashlib.sha256(canonical.encode()).hexdigest()[:8]


class ExtractionConfig(BaseModel, frozen=True):
    """Global infrastructure settings for the extraction pipeline.

    These settings describe the runtime environment — which model to use,
    how many workers to run, batch sizes, etc. They don't vary per source
    or document type; they vary per deployment (e.g. cheaper model in dev).

    Per-document-type processing decisions (chunking strategy, entity
    classifications) are derived from DocumentType, not from this config.
    """

    extraction_model: ApprovedModel = "eu.anthropic.claude-sonnet-4-6"
    embeddings_model: str = "amazon.titan-embed-text-v2:0"
    region: str = "eu-west-2"
    extraction_batch_size: int = Field(default=20000, gt=0)
    extraction_num_workers: int = Field(default=1, gt=0)
    extraction_num_threads_per_worker: int = Field(default=2, gt=0)
    max_tokens: int = Field(default=42768, gt=0)
    temperature: float | None = Field(default=0.0, ge=0.0, le=1.0)
    read_timeout: int = Field(default=600, gt=0)
    enable_cache: bool = True

    @property
    def uses_temperature(self) -> bool:
        """Whether the model takes a temperature. If not, `temperature` has no effect on its answers."""
        return self.extraction_model not in MODELS_WITHOUT_TEMPERATURE

    def request_temperature(self) -> float | None:
        """The temperature to send, or None for a model that ignores it.

        Raises:
            ValueError: If the model takes a temperature and none is set. Leaving it out would change the answers
                without changing the fingerprint.
        """
        if not self.uses_temperature:
            return None
        if self.temperature is None:
            raise ValueError("ExtractionConfig.temperature must be set to call the model")
        return self.temperature

    def fingerprint(self, prompt_template: str, *prompt_inputs: str) -> str:
        """A short, stable hash of everything that decides what the model is asked and how it answers.

        Args:
            prompt_template: The prompt the stage sends.
            prompt_inputs: Anything else the prompt is filled with that is fixed for the stage, such as the
                entity classifications it is told to prefer.

        Returns:
            Eight hex characters. The same model, sampling settings, prompt and inputs always give the same value.
            A temperature does not count for a model that ignores it.
        """
        temperature = str(self.temperature) if self.uses_temperature else "no temperature"
        canonical = "|".join([self.extraction_model, temperature, str(self.max_tokens), prompt_template])
        canonical += "".join(f"|{value}" for value in prompt_inputs)
        return hashlib.sha256(canonical.encode()).hexdigest()[:8]
