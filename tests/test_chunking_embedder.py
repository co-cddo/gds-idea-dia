"""Tests for dia.chunking.embedder."""

import io
import json
import threading

import pytest
from botocore.exceptions import ClientError

from dia.chunking.embedder import (
    CONCURRENCY,
    MAX_EMBED_CHARS,
    EmbeddingFailure,
    TitanEmbedder,
    bedrock_client_config,
)


def _error(code: str, message: str = "boom") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "InvokeModel")


class FakeRuntime:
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


class TestTitanEmbedder:
    def test_each_text_is_one_call_and_the_order_is_kept(self):
        runtime = FakeRuntime()

        vectors = TitanEmbedder(runtime, model_id="the-model")(["a", "bbb", "cc"])

        assert vectors == [[1.0], [3.0], [2.0]]
        assert sorted(c["text"] for c in runtime.calls) == ["a", "bbb", "cc"]
        assert {c["modelId"] for c in runtime.calls} == {"the-model"}

    def test_no_texts_make_no_calls(self):
        runtime = FakeRuntime()

        assert TitanEmbedder(runtime, model_id="m")([]) == []
        assert runtime.calls == []

    def test_calls_run_in_several_threads(self):
        runtime = FakeRuntime()

        TitanEmbedder(runtime, model_id="m", concurrency=4)([f"text {i}" for i in range(40)])

        assert len(runtime.threads) > 1

    def test_an_invalid_text_is_a_failure_in_its_place_and_the_others_are_embedded(self):
        runtime = FakeRuntime({"bad": _error("ValidationException", "Too many input tokens")})

        results = TitanEmbedder(runtime, model_id="m")(["ok", "bad", "fine"])

        assert results == [[2.0], EmbeddingFailure("Too many input tokens"), [4.0]]

    @pytest.mark.parametrize("code", ["ThrottlingException", "ExpiredTokenException", "AccessDeniedException"])
    def test_any_other_error_is_not_hidden(self, code):
        runtime = FakeRuntime({"x": _error(code)})

        with pytest.raises(ClientError) as raised:
            TitanEmbedder(runtime, model_id="m")(["x"])

        assert raised.value.response["Error"]["Code"] == code


def test_the_client_has_a_connection_for_every_call_in_flight():
    config = bedrock_client_config()

    assert config.max_pool_connections == CONCURRENCY
    assert config.retries["mode"] == "adaptive"


class TestOverLongWindows:
    def test_a_window_over_the_limit_is_cut_for_the_model_and_the_document_does_not_fail(self):
        runtime = FakeRuntime()

        (vector,) = TitanEmbedder(runtime, model_id="m")(["x" * (MAX_EMBED_CHARS + 5000)])

        assert vector == [float(MAX_EMBED_CHARS)]
        assert len(runtime.calls[0]["text"]) == MAX_EMBED_CHARS

    def test_a_short_window_is_sent_whole(self):
        runtime = FakeRuntime()

        TitanEmbedder(runtime, model_id="m")(["short"])

        assert runtime.calls[0]["text"] == "short"
