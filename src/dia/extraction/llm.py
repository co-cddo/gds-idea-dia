"""The Bedrock model the extraction stages call, built from `ExtractionConfig`.

The graphrag-toolkit's own `to_llm` builds a model from its global config and ignores ours, and some of
its fallbacks pick another model. Here the model is built from `ExtractionConfig` with a client we
configure, so the settings that decide the answer (model, temperature, max tokens) are the ones the
fingerprint records.
"""

from typing import Any

from botocore.config import Config
from llama_index.llms.bedrock_converse import BedrockConverse
from llama_index.llms.bedrock_converse.utils import ThinkingDict

from dia.config import MODELS_THINKING_BY_DEFAULT, ExtractionConfig

# First guesses, not tuned on real runs. botocore retries throttling a few times; llama_index then retries
# a throttled or timed-out call up to `MAX_CALL_ATTEMPTS` times, waiting 4 to 10 seconds between them.
BOTOCORE_MAX_ATTEMPTS = 4
MAX_CALL_ATTEMPTS = 10
CONNECT_TIMEOUT_SECONDS = 60


def llm_client_config(config: ExtractionConfig) -> Config:
    """The botocore config for the `bedrock-runtime` client given to `build_llm`."""
    return Config(
        retries={"max_attempts": BOTOCORE_MAX_ATTEMPTS, "mode": "adaptive"},
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
        read_timeout=config.read_timeout,
        max_pool_connections=config.extraction_num_threads_per_worker,
    )


def build_llm(config: ExtractionConfig, client: Any) -> BedrockConverse:
    """The model an extraction stage calls.

    Args:
        config: The extraction settings. `extraction_model` is used as given, so it is never swapped
            for a default. A model that thinks by default is told not to.
        client: A `bedrock-runtime` client, built with `llm_client_config(config)` and a region that
            serves the model.

    Raises:
        ValueError: If `config.temperature` is None for a model that takes one. Leaving it out would change the
            answers without changing the fingerprint.
    """
    if config.uses_temperature and config.temperature is None:
        raise ValueError("ExtractionConfig.temperature must be set to call the model")
    thinking: ThinkingDict | None = (
        {"type": "disabled"} if config.extraction_model in MODELS_THINKING_BY_DEFAULT else None
    )
    return BedrockConverse(
        model=config.extraction_model,
        temperature=config.temperature or 0.0,
        max_tokens=config.max_tokens,
        max_retries=MAX_CALL_ATTEMPTS,
        thinking=thinking,
        client=client,
    )
