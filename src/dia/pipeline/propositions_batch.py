"""The propositions stage as a batch stage: what `run_batch_stage` needs to know about propositions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from dia.extraction.propositions import PROPOSITIONS_METADATA_KEY, PropositionExtractor
from dia.pipeline.batch_stage import BatchStageSpec, UpstreamOutput
from dia.pipeline.models import PropositionsOutput
from dia.pipeline.output_reader import read_chunk_output
from dia.pipeline_ledger import Stage


def _make_output(**fields: Any) -> dict[str, Any]:
    """The propositions output file's content, from the fields `run_batch_stage` collects."""
    return asdict(PropositionsOutput(proposed_at=datetime.now(tz=UTC).isoformat(), **fields))


def propositions_spec(
    extractor: PropositionExtractor, read_upstream: Callable[[str], UpstreamOutput] = read_chunk_output
) -> BatchStageSpec:
    """The propositions stage for `run_batch_stage`.

    Args:
        extractor: Gives the prompt for a chunk and reads the model's answer, as the on-demand path does.
        read_upstream: Reads a chunk output from its ledger `output_location` (give it an S3 client).
    """
    return BatchStageSpec(
        stage=Stage.PROPOSITIONS,
        read_upstream=read_upstream,
        render=extractor.render,
        parse=extractor.parse,
        count=len,
        metadata_key=PROPOSITIONS_METADATA_KEY,
        nothing_reason="no propositions",
        make_output=_make_output,
    )
