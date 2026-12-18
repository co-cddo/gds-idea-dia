"""Tests for dia.pipeline.chunk_stage."""

import hashlib
import json
from dataclasses import asdict

import boto3
import pytest
from llama_index.core.schema import TextNode
from moto import mock_aws

from dia.chunking.embedder import DocumentEmbeddingError
from dia.config import ChunkingConfig
from dia.pipeline.chunk_stage import ChunkRunOptions, estimate_chunk_run, run_chunk_stage
from dia.pipeline.models import TextExtractionOutput
from dia.pipeline.text_reader import TextOutputMissingError, read_text_output
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status
from dia.writers import InMemoryWriter

SOURCE = "gats_business_cases"
MODEL = "amazon.titan-embed-text-v2:0"
CONFIG = ChunkingConfig(semantic_buffer_size=1)
OLD, NEW = "2026-11-01T10:00:00Z", "2026-11-24T10:15:00Z"
SENTENCES = [f"Sentence number {i} about topic {i // 3}. " for i in range(12)]
TEXT = "".join(SENTENCES)


def _vector(text: str) -> list[float]:
    return [b / 255 for b in hashlib.sha256(text.encode()).digest()[:8]]


class Embedder:
    """Fake model: records what it was asked, and rejects a document with a text that contains `fail_on`."""

    def __init__(self, fail_on: str | None = None):
        self.calls: list[list[str]] = []
        self.fail_on = fail_on

    def __call__(self, texts):
        self.calls.append(list(texts))
        if self.fail_on and any(self.fail_on in t for t in texts):
            raise DocumentEmbeddingError("a window is over the limit")
        return [_vector(t) for t in texts]

    @property
    def windows(self) -> int:
        return sum(len(c) for c in self.calls)


def _text(key: str, version: str = NEW, text: str = TEXT, department: str = "HMRC") -> TextExtractionOutput:
    return TextExtractionOutput(
        key=key,
        source_name=SOURCE,
        content_type="application/pdf",
        version=version,
        text=text,
        chars=len(text),
        metadata={"department_name": department},
        extracted_at="2026-12-04T09:00:00+00:00",
        code_version="text-1",
    )


class World:
    """The text stage's records and outputs, as a text reader and a record list."""

    def __init__(self):
        self.outputs: dict[str, TextExtractionOutput] = {}
        self.records: list[LedgerRecord] = []

    def add(
        self,
        key: str,
        version: str = NEW,
        text: str = TEXT,
        *,
        location: str | None = "default",
        department: str = "HMRC",
    ) -> None:
        where = f"out/{key}@{version}" if location == "default" else location
        self.records.append(
            LedgerRecord.done(SOURCE, Stage.TEXT, key, version, code_version="text-1", output_location=where)
        )
        if where:
            self.outputs[where] = _text(key, version, text, department)

    def read(self, location: str) -> TextExtractionOutput:
        try:
            return self.outputs[location]
        except KeyError:
            raise TextOutputMissingError(location) from None


@pytest.fixture
def world():
    return World()


@pytest.fixture
def ledger(tmp_path):
    return LocalLedger(tmp_path / "ledger")


@pytest.fixture
def writer():
    return InMemoryWriter()


def _run(world, ledger, writer, embedder=None, **options):
    embedder = embedder or Embedder()
    return run_chunk_stage(
        source=SOURCE,
        text_records=world.records,
        ledger=ledger,
        writer=writer,
        output_root="s3://chunks",
        embed=embedder,
        config=CONFIG,
        embeddings_model=MODEL,
        code_version="chunk-1",
        read_output=world.read,
        options=ChunkRunOptions(**options),
    )


def _chunk_records(ledger):
    return {(r.document_key, r.version): r for r in ledger.records(SOURCE, Stage.CHUNK)}


def test_a_document_is_chunked_written_and_recorded(world, ledger, writer):
    world.add("files/a.pdf")

    summary = _run(world, ledger, writer)

    assert (summary.done, summary.failed, summary.windows) == (1, [], 12)
    payload = writer.written[f"{SOURCE}/files/a.pdf.json"]
    assert (payload["key"], payload["version"], payload["fingerprint"]) == (
        "files/a.pdf",
        NEW,
        CONFIG.fingerprint(MODEL),
    )
    assert payload["code_version"] == "chunk-1"
    nodes = [TextNode.from_json(json.dumps(chunk)) for chunk in payload["chunks"]]
    assert "".join(n.text for n in nodes) == TEXT.strip()
    assert summary.chunks == len(nodes)
    record = _chunk_records(ledger)[("files/a.pdf", NEW)]
    assert record.status is Status.DONE
    assert record.output_location == f"s3://chunks/{SOURCE}/files/a.pdf.json"


def test_the_embedder_gets_every_window_once(world, ledger, writer):
    world.add("files/a.pdf")
    embedder = Embedder()

    _run(world, ledger, writer, embedder)

    assert len(embedder.calls) == 1
    assert len(embedder.calls[0]) == 12


def test_a_second_run_does_nothing(world, ledger, writer):
    world.add("files/a.pdf")
    _run(world, ledger, writer)
    embedder = Embedder()

    summary = _run(world, ledger, writer, embedder)

    assert (summary.already_done, summary.attempted, embedder.calls) == (1, 0, [])


def test_a_new_version_is_chunked_again(world, ledger, writer):
    world.add("files/a.pdf", OLD)
    _run(world, ledger, writer)
    world.add("files/a.pdf", NEW)

    summary = _run(world, ledger, writer)

    assert summary.done == 1
    assert {version for _, version in _chunk_records(ledger)} == {OLD, NEW}
    assert writer.written[f"{SOURCE}/files/a.pdf.json"]["version"] == NEW


def test_the_newest_document_goes_first_and_limit_counts_attempts(world, ledger, writer):
    world.add("files/old.pdf", OLD)
    world.add("files/new.pdf", NEW)

    summary = _run(world, ledger, writer, limit=1)

    assert summary.done == 1
    assert list(writer.written) == [f"{SOURCE}/files/new.pdf.json"]


def test_limit_must_be_at_least_one(world, ledger, writer):
    with pytest.raises(ValueError, match="limit"):
        ChunkRunOptions(limit=0)


def test_failed_text_records_are_ignored(world, ledger, writer):
    world.records.append(LedgerRecord.failed(SOURCE, Stage.TEXT, "files/bad.pdf", NEW, code_version="t", reason="x"))

    summary = _run(world, ledger, writer)

    assert (summary.text_done, summary.attempted) == (0, 0)


def test_a_text_record_with_no_output_location_is_skipped_without_reading(world, ledger, writer):
    world.add("files/legacy.pdf", location=None)

    summary = _run(world, ledger, writer)

    assert (summary.no_text_output, summary.attempted, summary.failed) == (1, 0, [])
    assert _chunk_records(ledger) == {}


def test_a_missing_text_output_is_counted_not_recorded(world, ledger, writer):
    world.add("files/a.pdf")
    world.outputs.clear()

    summary = _run(world, ledger, writer)

    assert (summary.text_missing, summary.attempted) == (["files/a.pdf"], 0)
    assert _chunk_records(ledger) == {}


def test_a_text_output_at_another_version_is_counted_not_recorded(world, ledger, writer):
    world.add("files/a.pdf", NEW)
    world.outputs["out/files/a.pdf@" + NEW] = _text("files/a.pdf", OLD)

    summary = _run(world, ledger, writer)

    assert summary.text_missing == ["files/a.pdf"]
    assert _chunk_records(ledger) == {}


def test_a_document_that_cannot_be_embedded_is_recorded_failed_and_the_run_goes_on(world, ledger, writer):
    world.add("files/bad.pdf", NEW, text=TEXT.replace("number 0", "number BAD"))
    world.add("files/good.pdf", OLD)

    summary = _run(world, ledger, writer, Embedder(fail_on="BAD"))

    assert summary.done == 1
    assert summary.failed == [("files/bad.pdf", "a window is over the limit")]
    record = _chunk_records(ledger)[("files/bad.pdf", NEW)]
    assert (record.status, record.reason) == (Status.FAILED, "a window is over the limit")
    assert f"{SOURCE}/files/bad.pdf.json" not in writer.written


def test_a_failed_document_waits_for_retry_failed(world, ledger, writer):
    world.add("files/bad.pdf", text=TEXT.replace("number 0", "number BAD"))
    _run(world, ledger, writer, Embedder(fail_on="BAD"))

    assert _run(world, ledger, writer).attempted == 0
    assert _run(world, ledger, writer, retry_failed=True).done == 1


def test_any_other_embedding_error_stops_the_run_and_records_nothing(world, ledger, writer):
    world.add("files/a.pdf")

    def expired(texts):
        raise RuntimeError("the security token has expired")

    with pytest.raises(RuntimeError, match="expired"):
        _run(world, ledger, writer, expired)

    assert _chunk_records(ledger) == {}
    assert writer.written == {}


def test_a_failed_write_records_nothing(world, ledger):
    world.add("files/a.pdf")

    class FailingWriter(InMemoryWriter):
        def write(self, key, payload):
            raise OSError("disk full")

    with pytest.raises(OSError):
        _run(world, ledger, FailingWriter())

    assert _chunk_records(ledger) == {}


def test_records_are_saved_after_each_document(world, ledger, writer):
    world.add("files/a.pdf", NEW)
    world.add("files/b.pdf", OLD)
    calls = 0

    def embed_then_stop(texts):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("stopped")
        return [_vector(t) for t in texts]

    with pytest.raises(RuntimeError):
        _run(world, ledger, writer, embed_then_stop)

    assert set(_chunk_records(ledger)) == {("files/a.pdf", NEW)}


def test_without_semantic_splitting_nothing_is_embedded(world, ledger, writer):
    world.add("files/a.pdf")
    embedder = Embedder()

    summary = run_chunk_stage(
        source=SOURCE,
        text_records=world.records,
        ledger=ledger,
        writer=writer,
        output_root="s3://chunks",
        embed=embedder,
        config=ChunkingConfig(use_semantic_splitting=False),
        embeddings_model=MODEL,
        code_version="chunk-1",
        read_output=world.read,
    )

    assert (summary.done, summary.windows, embedder.calls) == (1, 0, [])
    assert len(writer.written[f"{SOURCE}/files/a.pdf.json"]["chunks"]) == 1


def test_a_document_with_no_chunks_is_recorded_failed(world, ledger, writer):
    world.add("files/blank.pdf", text="   ")

    summary = _run(world, ledger, writer)

    assert summary.failed == [("files/blank.pdf", "no chunks")]


def test_the_same_text_gives_the_same_chunk_ids_on_a_new_run(world, ledger, writer, tmp_path):
    world.add("files/a.pdf")
    _run(world, ledger, writer)
    other_writer = InMemoryWriter()
    _run(world, LocalLedger(tmp_path / "other"), other_writer)

    ids = lambda w: [c["id_"] for c in w.written[f"{SOURCE}/files/a.pdf.json"]["chunks"]]  # noqa: E731
    assert ids(writer) == ids(other_writer)


class TestReadTextOutput:
    def test_reads_a_local_file(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text(json.dumps(asdict(_text("files/a.pdf"))))

        assert read_text_output(str(path)) == _text("files/a.pdf")

    def test_a_missing_local_file(self, tmp_path):
        with pytest.raises(TextOutputMissingError):
            read_text_output(str(tmp_path / "none.json"))

    def test_reads_from_s3(self):
        with mock_aws():
            s3 = boto3.client("s3", region_name="eu-west-2")
            s3.create_bucket(Bucket="out", CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})
            s3.put_object(Bucket="out", Key="src/files/a.pdf.json", Body=json.dumps(asdict(_text("files/a.pdf"))))

            assert read_text_output("s3://out/src/files/a.pdf.json", s3) == _text("files/a.pdf")
            with pytest.raises(TextOutputMissingError):
                read_text_output("s3://out/src/none.json", s3)

    def test_other_s3_errors_are_not_hidden(self):
        from botocore.exceptions import ClientError

        with mock_aws():
            s3 = boto3.client("s3", region_name="eu-west-2")
            with pytest.raises(ClientError):
                read_text_output("s3://no-such-bucket/key.json", s3)


def test_an_s3_location_needs_a_client():
    with pytest.raises(ValueError, match="S3 client"):
        read_text_output("s3://out/src/a.json")


class TestEmbedding:
    """Each document's windows go to `embed` in one call, and nothing else does."""

    def test_each_document_is_embedded_on_its_own(self, world, ledger, writer):
        for name, version in (("a", "2026-11-03T00:00:00Z"), ("b", "2026-11-02T00:00:00Z")):
            world.add(f"files/{name}.pdf", version)
        embedder = Embedder()

        summary = _run(world, ledger, writer, embedder)

        assert (summary.done, summary.windows) == (2, 24)
        assert [len(c) for c in embedder.calls] == [12, 12]

    def test_each_document_gets_its_own_windows_back(self, world, ledger, writer):
        world.add("files/a.pdf", NEW, text="".join(f"Alpha sentence {i} here. " for i in range(8)))
        world.add("files/b.pdf", OLD, text="".join(f"Bravo sentence {i} here. " for i in range(8)))

        _run(world, ledger, writer)

        for name, word in (("a", "Alpha"), ("b", "Bravo")):
            chunks = writer.written[f"{SOURCE}/files/{name}.pdf.json"]["chunks"]
            assert all(word in c["text"] for c in chunks)
            assert not any(("Bravo" if word == "Alpha" else "Alpha") in c["text"] for c in chunks)

    def test_one_bad_document_does_not_fail_the_next(self, world, ledger, writer):
        world.add("files/bad.pdf", NEW, text=TEXT.replace("number 0", "number BAD"))
        world.add("files/good.pdf", OLD)

        summary = _run(world, ledger, writer, Embedder(fail_on="BAD"))

        assert (summary.done, [k for k, _ in summary.failed]) == (1, ["files/bad.pdf"])

    def test_documents_with_no_windows_make_no_call(self, world, ledger, writer):
        world.add("files/a.pdf")
        embedder = Embedder()

        summary = run_chunk_stage(
            source=SOURCE,
            text_records=world.records,
            ledger=ledger,
            writer=writer,
            output_root="s3://chunks",
            embed=embedder,
            config=ChunkingConfig(use_semantic_splitting=False),
            embeddings_model=MODEL,
            code_version="chunk-1",
            read_output=world.read,
        )

        assert (summary.done, embedder.calls) == (1, [])

    def test_an_embedder_that_returns_the_wrong_number_of_results_stops_the_run(self, world, ledger, writer):
        world.add("files/a.pdf")

        with pytest.raises(RuntimeError, match="results for"):
            _run(world, ledger, writer, lambda texts: [])

        assert _chunk_records(ledger) == {}


class TestDepartments:
    def _two_departments(self, world):
        world.add("files/hmrc.pdf", "2026-11-03T00:00:00Z", department="HM Revenue and Customs")
        world.add("files/dft.pdf", "2026-11-02T00:00:00Z", department="Department for Transport")

    def test_only_the_chosen_departments_are_chunked_and_the_rest_are_counted(self, world, ledger, writer):
        self._two_departments(world)

        summary = _run(world, ledger, writer, departments=("Department for Transport",))

        assert list(writer.written) == [f"{SOURCE}/files/dft.pdf.json"]
        assert (summary.attempted, summary.other_department) == (1, 1)

    def test_names_match_ignoring_case_spaces_and_the(self, world, ledger, writer):
        world.add("files/a.pdf", department="The Home Office")

        summary = _run(world, ledger, writer, departments=("  home   OFFICE",))

        assert summary.done == 1

    def test_other_departments_do_not_count_towards_the_limit(self, world, ledger, writer):
        self._two_departments(world)

        summary = _run(world, ledger, writer, departments=("Department for Transport",), limit=1)

        assert (summary.done, summary.other_department) == (1, 1)

    def test_a_document_with_no_department_is_left_out(self, world, ledger, writer):
        world.add("files/a.pdf", department="")

        summary = _run(world, ledger, writer, departments=("HMRC",))

        assert (summary.attempted, summary.other_department) == (0, 1)

    def test_an_empty_list_of_departments_is_refused(self):
        with pytest.raises(ValueError, match="departments"):
            ChunkRunOptions(departments=())


class TestEstimate:
    def _estimate(self, world, ledger, config=CONFIG, **options):
        return estimate_chunk_run(
            source=SOURCE,
            text_records=world.records,
            ledger=ledger,
            config=config,
            read_output=world.read,
            options=ChunkRunOptions(**options),
        )

    def test_it_counts_the_windows_a_run_would_embed(self, world, ledger, writer):
        world.add("files/a.pdf")
        world.add("files/b.pdf", OLD)
        embedder = Embedder()
        estimate = self._estimate(world, ledger)

        _run(world, ledger, writer, embedder)

        assert estimate.windows == embedder.windows == 24
        assert estimate.summary.attempted == 2

    def test_it_writes_and_records_nothing(self, world, ledger, writer):
        world.add("files/a.pdf")

        self._estimate(world, ledger)

        assert writer.written == {} and _chunk_records(ledger) == {}

    def test_it_follows_the_limit_the_departments_and_what_is_already_done(self, world, ledger, writer):
        world.add("files/a.pdf", "2026-11-03T00:00:00Z", department="HMRC")
        world.add("files/b.pdf", "2026-11-02T00:00:00Z", department="HMRC")
        world.add("files/c.pdf", "2026-11-01T00:00:00Z", department="Home Office")
        _run(world, ledger, writer, limit=1)

        estimate = self._estimate(world, ledger, departments=("HMRC",))

        assert (estimate.summary.already_done, estimate.summary.attempted, estimate.summary.other_department) == (
            1,
            1,
            1,
        )

    def test_characters_are_capped_like_what_is_sent(self, world, ledger):
        world.add("files/a.pdf", text="word " * 18_000)  # no full stops: one sentence, one window
        one_piece = ChunkingConfig(sentence_chunk_size=100_000, semantic_buffer_size=1)

        estimate = self._estimate(world, ledger, one_piece)

        assert estimate.windows == 1 and estimate.characters == 20_000

    def test_tokens_cost_and_time_are_rough_figures_from_the_counts(self):
        from dia.pipeline.chunk_stage import ChunkEstimate, ChunkRunSummary

        estimate = ChunkEstimate(ChunkRunSummary(), windows=3000, characters=4_000_000)

        assert estimate.tokens == 1_000_000
        assert estimate.cost_gbp == pytest.approx(0.02 * 0.79)
        assert estimate.seconds == pytest.approx(100)
