"""Tests for dia.extraction.errors."""

from botocore.exceptions import ClientError
from graphrag_toolkit.lexical_graph.errors import ModelError

from dia.extraction.errors import DocumentExtractionError, rejected_as_invalid


def _wrapped(code: str, message: str = "nope") -> ModelError:
    """A `ModelError` raised from a Bedrock error, as the toolkit does."""
    try:
        try:
            raise ClientError({"Error": {"Code": code, "Message": message}}, "Converse")
        except ClientError as error:
            raise ModelError("failed") from error
    except ModelError as wrapped:
        return wrapped


def test_a_validation_error_from_bedrock_fails_the_document_with_its_message():
    result = rejected_as_invalid(_wrapped("ValidationException", "too long"))

    assert isinstance(result, DocumentExtractionError)
    assert str(result) == "too long"


def test_any_other_bedrock_error_is_left_to_stop_the_run():
    assert rejected_as_invalid(_wrapped("ThrottlingException")) is None


def test_an_error_with_no_bedrock_error_behind_it_is_left_to_stop_the_run():
    assert rejected_as_invalid(ModelError("network down")) is None
