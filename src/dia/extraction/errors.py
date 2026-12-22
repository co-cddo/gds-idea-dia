"""Errors shared by the stages that ask the model about chunks (propositions and topics)."""

from typing import NoReturn

from botocore.exceptions import ClientError
from graphrag_toolkit.lexical_graph.errors import ModelError


class DocumentExtractionError(Exception):
    """The model rejects a chunk's text as invalid, for example because it is over the input limit."""


def _client_error(error: BaseException) -> ClientError | None:
    """The Bedrock error behind `error`, if any. The toolkit wraps what the model raises in a `ModelError`."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, ClientError):
            return cause
        cause = cause.__cause__
    return None


def raise_as_document_error(error: ModelError) -> NoReturn:
    """Raise `DocumentExtractionError` if the model rejected the input as invalid, which fails only that document.

    For any other error (throttling that outlasted the retries, no permission, an expired login) it raises `error`
    as it is, so the run stops.
    """
    behind = _client_error(error)
    if behind is not None and behind.response.get("Error", {}).get("Code") == "ValidationException":
        raise DocumentExtractionError(behind.response["Error"].get("Message", "invalid input")) from error
    raise error
