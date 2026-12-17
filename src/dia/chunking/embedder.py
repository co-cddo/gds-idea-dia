"""Embed the sentence windows of many documents: Titan on demand, or a Bedrock batch job.

Both take a list of texts and give back one entry per text, in order: the vector, or an
`EmbeddingFailure` for a text the model cannot embed (for example one over its input limit). A text
that fails does not fail the others. Anything else that goes wrong (an expired login, no permission,
a batch job that fails) is raised and stops the run.
"""

import json
import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from botocore.config import Config
from botocore.exceptions import ClientError

from dia.embeddings import BatchEmbeddingRequest, BatchEmbeddingResult, BatchJob, embed_with_batch_jobs

logger = logging.getLogger(__name__)

# First guesses, not tuned on real runs: Titan calls in flight at once, and botocore's retry and
# timeout settings for the client the CLI builds (see `bedrock_client_config`).
CONCURRENCY = 8
MAX_ATTEMPTS = 8
READ_TIMEOUT_SECONDS = 120
BATCH_POLL_SECONDS = 30.0


@dataclass(frozen=True)
class EmbeddingFailure:
    """A text that could not be embedded, and why."""

    reason: str


Embedding = list[float] | EmbeddingFailure
Embedder = Callable[[Sequence[str]], list[Embedding]]


def bedrock_client_config() -> Config:
    """The botocore config for the `bedrock-runtime` client given to `TitanEmbedder`."""
    return Config(
        retries={"max_attempts": MAX_ATTEMPTS, "mode": "adaptive"},
        max_pool_connections=CONCURRENCY,
        read_timeout=READ_TIMEOUT_SECONDS,
    )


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

    def __call__(self, texts: Sequence[str]) -> list[Embedding]:
        """Embed each text, keeping the order.

        Raises:
            botocore.exceptions.ClientError: Any Bedrock error other than an invalid text
                (throttling that outlasted the retries, no permission, an expired login).
        """
        with ThreadPoolExecutor(self._concurrency) as pool:
            return list(pool.map(self._embed, texts))

    def _embed(self, text: str) -> Embedding:
        try:
            response = self._client.invoke_model(modelId=self._model_id, body=json.dumps({"inputText": text}))
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "ValidationException":
                return EmbeddingFailure(error.response["Error"].get("Message", "invalid input"))
            raise
        return json.loads(response["body"].read())["embedding"]


class BatchEmbedder:
    """Embeds texts with Bedrock batch jobs, and waits for them.

    Each call starts one job (or more, if the texts are over a job's limits), padded to Bedrock's
    minimum of 100 records. `jobs` and `padding` count what this embedder has submitted so far.

    Args:
        bedrock_client: A `bedrock` client (not `bedrock-runtime`).
        s3_client: An S3 client that can write to `bucket`.
        model_id: The embedding model.
        role_arn: The role Bedrock runs the jobs as.
        bucket: The batch bucket.
        key_prefix: Where in the bucket the jobs' files go.
        poll_interval_seconds: How often to ask Bedrock how a job is doing.
    """

    def __init__(
        self,
        *,
        bedrock_client: Any,
        s3_client: Any,
        model_id: str,
        role_arn: str,
        bucket: str,
        key_prefix: str,
        poll_interval_seconds: float = BATCH_POLL_SECONDS,
    ) -> None:
        self._bedrock_client = bedrock_client
        self._s3_client = s3_client
        self._model_id = model_id
        self._role_arn = role_arn
        self._bucket = bucket
        self._key_prefix = key_prefix
        self._poll_interval_seconds = poll_interval_seconds
        self.jobs = 0
        self.padding = 0

    def __call__(self, texts: Sequence[str]) -> list[Embedding]:
        """Embed each text, keeping the order.

        Raises:
            dia.embeddings.BatchEmbeddingJobError: A job Failed, was Stopped, or Expired.
        """
        if not texts:
            return []
        requests: list[BatchEmbeddingRequest] = [
            BatchEmbeddingRequest(str(index), text) for index, text in enumerate(texts)
        ]
        results: list[BatchEmbeddingResult] = embed_with_batch_jobs(
            requests,
            model_id=self._model_id,
            role_arn=self._role_arn,
            bucket=self._bucket,
            key_prefix=self._key_prefix,
            bedrock_client=self._bedrock_client,
            s3_client=self._s3_client,
            poll_interval_seconds=self._poll_interval_seconds,
            on_submit=self._count,
        )
        return [
            result.embedding if result.embedding is not None else EmbeddingFailure(result.error or "no embedding")
            for result in results
        ]

    def _count(self, jobs: list[BatchJob]) -> None:
        self.jobs += len(jobs)
        self.padding += sum(job.padding for job in jobs)
