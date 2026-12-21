"""Read back a stage's output: the text stage's, the chunk stage's, and (later) the stages after them.

A ledger record's `output_location` says where a stage wrote a document: `s3://bucket/key` in a task, a
local path on a laptop. `read_output_json` reads either, and each stage's reader turns the JSON into
that stage's model.
"""

import json
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from dia.pipeline.models import ChunkOutput, PropositionsOutput, TextExtractionOutput

_MISSING_KEY_CODES = {"NoSuchKey", "404"}


def is_missing_key(error: ClientError) -> bool:
    """Whether an S3 error means the object is not there (as opposed to no access, or an expired login)."""
    return error.response.get("Error", {}).get("Code") in _MISSING_KEY_CODES


class OutputMissingError(Exception):
    """A stage's output is not where the ledger says it is."""


def read_output_json(location: str, s3_client: Any = None) -> dict[str, Any]:
    """Read one output file, from S3 or from local disk.

    Args:
        location: The ledger record's `output_location`: `s3://bucket/key`, or a local path.
        s3_client: An S3 client. Required for an `s3://` location.

    Returns:
        The parsed JSON.

    Raises:
        ValueError: The location is `s3://` and no client was given.
        OutputMissingError: Nothing is at the location.
        botocore.exceptions.ClientError: S3 could not be read for another reason.
    """
    if location.startswith("s3://"):
        if s3_client is None:
            raise ValueError(f"an S3 client is needed to read {location}")
        bucket, _, key = location.removeprefix("s3://").partition("/")
        try:
            body = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
        except ClientError as error:
            if is_missing_key(error):
                raise OutputMissingError(location) from error
            raise
        return json.loads(body)
    try:
        return json.loads(Path(location).read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise OutputMissingError(location) from error


def read_text_output(location: str, s3_client: Any = None) -> TextExtractionOutput:
    """Read one text stage output. Arguments and errors are as for `read_output_json`."""
    return TextExtractionOutput(**read_output_json(location, s3_client))


def read_chunk_output(location: str, s3_client: Any = None) -> ChunkOutput:
    """Read one chunk stage output. Arguments and errors are as for `read_output_json`."""
    return ChunkOutput(**read_output_json(location, s3_client))


def read_propositions_output(location: str, s3_client: Any = None) -> PropositionsOutput:
    """Read one propositions stage output. Arguments and errors are as for `read_output_json`."""
    return PropositionsOutput(**read_output_json(location, s3_client))
