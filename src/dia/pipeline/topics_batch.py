"""The topics stage as a batch stage: what `run_batch_stage` needs to know about topics."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from dia.extraction.topics import TOPICS_METADATA_KEY, ChunkTopicExtractor
from dia.pipeline.batch_stage import BatchStageSpec, UpstreamOutput
from dia.pipeline.models import TopicsOutput
from dia.pipeline.output_reader import read_propositions_output
from dia.pipeline_ledger import Stage


def _make_output(**fields: Any) -> dict[str, Any]:
    """The topics output file's content, from the fields `run_batch_stage` collects."""
    return asdict(TopicsOutput(topics_extracted_at=datetime.now(tz=UTC).isoformat(), **fields))


def topics_spec(
    extractor: ChunkTopicExtractor, read_upstream: Callable[[str], UpstreamOutput] = read_propositions_output
) -> BatchStageSpec:
    """The topics stage for `run_batch_stage`.

    Args:
        extractor: Gives the prompt for a chunk and reads the model's answer, as the on-demand path does.
        read_upstream: Reads a propositions output from its ledger `output_location` (give it an S3 client).
    """
    return BatchStageSpec(
        stage=Stage.TOPICS,
        read_upstream=read_upstream,
        render=extractor.render,
        parse=extractor.parse,
        count=extractor.count,
        metadata_key=TOPICS_METADATA_KEY,
        nothing_reason="no topics",
        make_output=_make_output,
    )
