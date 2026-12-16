"""Embed text with Titan through on-demand Bedrock calls."""

import json
import logging
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from botocore.config import Config
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

# First guesses, not tuned on real runs: Titan calls in flight at once, and botocore's retry and
# timeout settings for the client the CLI builds (see `bedrock_client_config`).
CONCURRENCY = 8
MAX_ATTEMPTS = 8
READ_TIMEOUT_SECONDS = 120


def bedrock_client_config() -> Config:
    """The botocore config for the `bedrock-runtime` client given to `TitanEmbedder`."""
    return Config(
        retries={"max_attempts": MAX_ATTEMPTS, "mode": "adaptive"},
        max_pool_connections=CONCURRENCY * 2,
        read_timeout=READ_TIMEOUT_SECONDS,
    )


class DocumentEmbeddingError(Exception):
    """One document's texts cannot be embedded, for example a window over the model's input limit."""


class TitanEmbedder:
    """Embeds texts one call each, several at a time. Titan takes a single text per call.

    Args:
        client: A `bedrock-runtime` client. Give it a retrying config: throttling is retried by
            botocore, and one that still fails is raised and stops the run.
        model_id: The Titan text embeddings model, such as `ExtractionConfig().embeddings_model`.
        concurrency: How many calls are in flight at once.
    """

    def __init__(self, client: Any, model_id: str, concurrency: int = CONCURRENCY) -> None:
        self._client = client
        self._model_id = model_id
        self._concurrency = concurrency

    def __call__(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed each text, keeping the order.

        Raises:
            DocumentEmbeddingError: Bedrock rejects a text as invalid, such as one over the input limit.
            botocore.exceptions.ClientError: Any other Bedrock error (throttling that outlasted the
                retries, no permission, an expired login).
        """
        with ThreadPoolExecutor(self._concurrency) as pool:
            return list(pool.map(self._embed, texts))

    def _embed(self, text: str) -> list[float]:
        try:
            response = self._client.invoke_model(modelId=self._model_id, body=json.dumps({"inputText": text}))
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "ValidationException":
                raise DocumentEmbeddingError(error.response["Error"].get("Message", "invalid input")) from error
            raise
        return json.loads(response["body"].read())["embedding"]
