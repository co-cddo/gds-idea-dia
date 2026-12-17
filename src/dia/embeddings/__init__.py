"""Bedrock embedding utilities, designed to be extractable to their own package.

Contract for anything added under this module:
  - No imports from dia.config, dia.pipeline.*, dia.document_types or any other
    dia-specific module.
  - Only third-party dependencies (boto3). Not graphrag_toolkit: it pulls in a heavy,
    project-adjacent dependency tree that would undermine "generically reusable".
  - Public functions take plain parameters (role_arn, bucket, model_id, ...), never dia's
    config objects. The chunk stage (dia.pipeline.chunk_stage) is the adapter layer that
    translates our config into these.

See docs/adr/0001-lower-level-graphrag-toolkit-usage.md.
"""

from dia.embeddings.bedrock_batch_client import (
    BEDROCK_MIN_BATCH_SIZE,
    BatchEmbeddingJobError,
    BatchEmbeddingRequest,
    BatchEmbeddingResult,
    BatchJob,
    BatchWaitTimeoutError,
    JobState,
    JobStatus,
    collect_batch_embeddings,
    embed_with_batch_jobs,
    get_job_state,
    submit_batch_embeddings,
    wait_for_jobs,
)

__all__ = [
    "BEDROCK_MIN_BATCH_SIZE",
    "BatchEmbeddingJobError",
    "BatchEmbeddingRequest",
    "BatchEmbeddingResult",
    "BatchJob",
    "BatchWaitTimeoutError",
    "JobState",
    "JobStatus",
    "collect_batch_embeddings",
    "embed_with_batch_jobs",
    "get_job_state",
    "submit_batch_embeddings",
    "wait_for_jobs",
]
