"""Tests for dia.chunking.embedder."""

import io
import json
import threading

import pytest
from botocore.exceptions import ClientError

from dia.chunking.embedder import CONCURRENCY, DocumentEmbeddingError, TitanEmbedder, bedrock_client_config


def _error(code: str, message: str = "boom") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "InvokeModel")


class FakeBedrock:
    def __init__(self, fail: dict[str, Exception] | None = None):
        self.fail = fail or {}
        self.calls: list[dict] = []
        self.threads: set[int] = set()

    def invoke_model(self, **kwargs):  # boto3 passes modelId, body
        text = json.loads(kwargs["body"])["inputText"]
        self.calls.append({"modelId": kwargs["modelId"], "text": text})
        self.threads.add(threading.get_ident())
        if text in self.fail:
            raise self.fail[text]
        return {"body": io.BytesIO(json.dumps({"embedding": [float(len(text))]}).encode())}


def test_each_text_is_one_call_and_the_order_is_kept():
    bedrock = FakeBedrock()

    vectors = TitanEmbedder(bedrock, model_id="the-model")(["a", "bbb", "cc"])

    assert vectors == [[1.0], [3.0], [2.0]]
    assert sorted(c["text"] for c in bedrock.calls) == ["a", "bbb", "cc"]
    assert {c["modelId"] for c in bedrock.calls} == {"the-model"}


def test_no_texts_make_no_calls():
    bedrock = FakeBedrock()

    assert TitanEmbedder(bedrock, model_id="m")([]) == []
    assert bedrock.calls == []


def test_calls_run_in_several_threads():
    bedrock = FakeBedrock()

    TitanEmbedder(bedrock, model_id="m", concurrency=4)([f"text {i}" for i in range(40)])

    assert len(bedrock.threads) > 1


def test_an_invalid_text_is_a_document_error():
    bedrock = FakeBedrock({"bad": _error("ValidationException", "Too many input tokens")})

    with pytest.raises(DocumentEmbeddingError, match="Too many input tokens"):
        TitanEmbedder(bedrock, model_id="m")(["ok", "bad"])


@pytest.mark.parametrize("code", ["ThrottlingException", "ExpiredTokenException", "AccessDeniedException"])
def test_any_other_error_is_not_hidden(code):
    bedrock = FakeBedrock({"x": _error(code)})

    with pytest.raises(ClientError) as raised:
        TitanEmbedder(bedrock, model_id="m")(["x"])

    assert raised.value.response["Error"]["Code"] == code


def test_the_client_has_a_connection_for_every_call_in_flight():
    config = bedrock_client_config()

    assert config.max_pool_connections == CONCURRENCY
    assert config.retries["mode"] == "adaptive"
