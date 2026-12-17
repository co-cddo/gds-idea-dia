"""Tests for dia.chunking.embedder."""

import io
import json
import threading

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from dia.chunking.embedder import (
    CONCURRENCY,
    BatchEmbedder,
    EmbeddingFailure,
    TitanEmbedder,
    bedrock_client_config,
)
from dia.embeddings import BatchEmbeddingJobError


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


BUCKET = "test-batch-bucket"


class FakeBedrock:
    """Completes every job at once, and writes the output Bedrock would, from `vectors`."""

    def __init__(self, s3, vectors, *, status="Completed", errors=()):
        self.s3, self.vectors, self.status, self.errors = s3, vectors, status, set(errors)
        self.jobs: list[dict] = []

    def create_model_invocation_job(self, **kwargs):
        self.jobs.append(kwargs)
        in_key = kwargs["inputDataConfig"]["s3InputDataConfig"]["s3Uri"].removeprefix(f"s3://{BUCKET}/")
        out_prefix = kwargs["outputDataConfig"]["s3OutputDataConfig"]["s3Uri"].removeprefix(f"s3://{BUCKET}/")
        lines = self.s3.get_object(Bucket=BUCKET, Key=in_key)["Body"].read().decode().splitlines()
        rows = []
        for row in map(json.loads, lines):
            text = row["modelInput"]["inputText"]
            if row["recordId"] in self.errors:
                rows.append({"recordId": row["recordId"], "error": "too long"})
            else:
                rows.append({"recordId": row["recordId"], "modelOutput": {"embedding": self.vectors(text)}})
        body = "\n".join(json.dumps(r) for r in reversed(rows)).encode()
        self.s3.put_object(Bucket=BUCKET, Key=f"{out_prefix}input.jsonl.out", Body=body)
        return {"jobArn": f"arn:job/{len(self.jobs)}"}

    def get_model_invocation_job(self, jobIdentifier):  # noqa: N803 - boto3's kwarg name
        return {"status": self.status, "message": "model unavailable"}


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
        yield client


def _batch_embedder(s3, bedrock) -> BatchEmbedder:
    return BatchEmbedder(
        bedrock_client=bedrock,
        s3_client=s3,
        model_id="m",
        role_arn="arn:role",
        bucket=BUCKET,
        key_prefix="chunking/src",
        poll_interval_seconds=0,
    )


class TestBatchEmbedder:
    def test_embeds_every_text_in_order_with_one_padded_job(self, s3):
        bedrock = FakeBedrock(s3, lambda text: [float(len(text))])
        embedder = _batch_embedder(s3, bedrock)

        results = embedder(["a", "bbb", "cc"])

        assert results == [[1.0], [3.0], [2.0]]
        assert (embedder.jobs, embedder.padding, len(bedrock.jobs)) == (1, 97, 1)

    def test_counts_add_up_over_calls(self, s3):
        embedder = _batch_embedder(s3, FakeBedrock(s3, lambda text: [1.0]))

        embedder(["a"] * 10)
        embedder(["b"] * 150)

        assert (embedder.jobs, embedder.padding) == (2, 90)

    def test_a_record_the_model_rejects_is_a_failure_in_its_place(self, s3):
        embedder = _batch_embedder(s3, FakeBedrock(s3, lambda text: [1.0], errors={"1"}))

        results = embedder(["a", "b", "c"])

        assert results[0] == [1.0] and results[2] == [1.0]
        assert isinstance(results[1], EmbeddingFailure) and "too long" in results[1].reason

    def test_a_failed_job_stops_the_run(self, s3):
        embedder = _batch_embedder(s3, FakeBedrock(s3, lambda text: [1.0], status="Failed"))

        with pytest.raises(BatchEmbeddingJobError, match="model unavailable"):
            embedder(["a"])

    def test_no_texts_start_no_job(self, s3):
        bedrock = FakeBedrock(s3, lambda text: [1.0])

        assert _batch_embedder(s3, bedrock)([]) == []
        assert bedrock.jobs == []


def test_the_client_has_a_connection_for_every_call_in_flight():
    config = bedrock_client_config()

    assert config.max_pool_connections == CONCURRENCY
    assert config.retries["mode"] == "adaptive"
