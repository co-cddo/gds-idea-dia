"""Read back the text stage's outputs."""

import json
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from dia.pipeline.models import TextExtractionOutput

_MISSING_KEY_CODES = {"NoSuchKey", "404"}


def is_missing_key(error: ClientError) -> bool:
    """Whether an S3 error means the object is not there (as opposed to no access, or an expired login)."""
    return error.response.get("Error", {}).get("Code") in _MISSING_KEY_CODES


class TextOutputMissingError(Exception):
    """The text output is not where the ledger says it is."""


def read_text_output(location: str, s3_client: Any = None) -> TextExtractionOutput:
    """Read one text output, from S3 or from local disk.

    Args:
        location: The ledger record's `output_location`: `s3://bucket/key`, or a local path.
        s3_client: An S3 client. Required for an `s3://` location.

    Returns:
        The parsed output.

    Raises:
        ValueError: The location is `s3://` and no client was given.
        TextOutputMissingError: Nothing is at the location.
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
                raise TextOutputMissingError(location) from error
            raise
        return TextExtractionOutput(**json.loads(body))
    try:
        return TextExtractionOutput(**json.loads(Path(location).read_text(encoding="utf-8")))
    except FileNotFoundError as error:
        raise TextOutputMissingError(location) from error
