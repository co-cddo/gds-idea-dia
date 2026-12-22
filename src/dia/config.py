"""Global extraction configuration and chunking strategies.

ExtractionConfig holds infrastructure/runtime settings (model, batch size, workers)
that don't vary per source or document type — they vary per deployment.

ChunkingConfig holds the text splitting strategy. Per-document-type chunking is
derived from DocumentType, not configured globally.
"""

import hashlib
from enum import StrEnum

from pydantic import BaseModel, Field


class ApprovedModel(StrEnum):
    """The models an extraction stage may call, by their Bedrock model ID."""

    SONNET_4_5 = "anthropic.claude-sonnet-4-5-20250929-v1:0"
    SONNET_4_6 = "eu.anthropic.claude-sonnet-4-6"
    OPUS_5 = "eu.anthropic.claude-opus-5"

    @property
    def takes_temperature(self) -> bool:
        """Whether the model uses a temperature. Opus 5 does not: llama_index leaves it out of the request.

        A test checks this against llama_index, so an upgrade that changes it fails.
        """
        return self is not ApprovedModel.OPUS_5

    @property
    def thinks_by_default(self) -> bool:
        """Whether the model thinks before answering unless told not to (AWS model card).

        The thinking is billed as output, and extraction needs none, so `dia.extraction.llm.build_llm`
        turns it off.
        """
        return self is ApprovedModel.OPUS_5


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

    extraction_model: ApprovedModel = ApprovedModel.SONNET_4_6
    embeddings_model: str = "amazon.titan-embed-text-v2:0"
    region: str = "eu-west-2"
    extraction_batch_size: int = Field(default=20000, gt=0)
    extraction_num_workers: int = Field(default=1, gt=0)
    extraction_num_threads_per_worker: int = Field(default=2, gt=0)
    max_tokens: int = Field(default=42768, gt=0)
    temperature: float | None = Field(default=0.0, ge=0.0, le=1.0)
    read_timeout: int = Field(default=600, gt=0)
    enable_cache: bool = True

    def request_temperature(self) -> float | None:
        """The temperature to send, or None for a model that ignores it.

        Raises:
            ValueError: If the model takes a temperature and none is set. Leaving it out would change the answers
                without changing the fingerprint.
        """
        if not self.extraction_model.takes_temperature:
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
        temperature = str(self.temperature) if self.extraction_model.takes_temperature else "no temperature"
        canonical = "|".join([self.extraction_model, temperature, str(self.max_tokens), prompt_template])
        canonical += "".join(f"|{value}" for value in prompt_inputs)
        return hashlib.sha256(canonical.encode()).hexdigest()[:8]
