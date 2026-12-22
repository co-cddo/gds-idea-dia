"""Tests for dia.extraction.errors."""

import pytest
from botocore.exceptions import ClientError
from graphrag_toolkit.lexical_graph.errors import ModelError

from dia.extraction.errors import DocumentExtractionError, raise_as_document_error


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
    error = _wrapped("ValidationException", "too long")

    with pytest.raises(DocumentExtractionError, match="too long") as raised:
        raise_as_document_error(error)

    assert raised.value.__cause__ is error


def test_any_other_bedrock_error_is_raised_as_it_is_to_stop_the_run():
    error = _wrapped("ThrottlingException")

    with pytest.raises(ModelError) as raised:
        raise_as_document_error(error)

    assert raised.value is error


def test_an_error_with_no_bedrock_error_behind_it_is_raised_as_it_is_to_stop_the_run():
    error = ModelError("network down")

    with pytest.raises(ModelError) as raised:
        raise_as_document_error(error)

    assert raised.value is error
