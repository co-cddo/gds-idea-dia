"""Tests for dia.pipeline.propositions_stage."""

import pytest

from dia.chunking.embedder import GBP_PER_USD
from dia.extraction.propositions import (
    INPUT_PRICE_PER_1000_TOKENS_USD,
    OUTPUT_PRICE_PER_1000_TOKENS_USD,
    PROMPT_TEMPLATE,
    PROPOSITIONS_METADATA_KEY,
    DocumentExtractionError,
)
from dia.pipeline.models import ChunkOutput
from dia.pipeline.output_reader import OutputMissingError
from dia.pipeline.propositions_stage import (
    PropositionsEstimate,
    PropositionsRunSummary,
    estimate_propositions_run,
    run_propositions_stage,
)
from dia.pipeline.run_options import RunOptions
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status
from dia.writers import InMemoryWriter

SOURCE = "gats_business_cases"
OLD, NEW = "2026-11-01T10:00:00Z", "2026-11-24T10:15:00Z"
FINGERPRINT = "1a2b3c4d"


def _chunk_output(key: str, version: str = NEW, department: str = "HMRC", texts=("One.", "Two.")) -> ChunkOutput:
    chunks = [
        {
            "id_": f"{key}#{i}",
            "text": text,
            "metadata": {"department_name": department, "key": key},
            "relationships": {},
            "class_name": "TextNode",
        }
        for i, text in enumerate(texts)
    ]
    return ChunkOutput(
        key=key,
        source_name=SOURCE,
        version=version,
        fingerprint="chunk-fp",
        code_version="chunk-1",
        chunked_at="2026-12-16T10:00:00+00:00",
        chunks=chunks,
    )


class World:
    """The chunk stage's records and outputs, as a chunk reader and a record list."""

    def __init__(self):
        self.outputs: dict[str, ChunkOutput] = {}
        self.records: list[LedgerRecord] = []

    def add(self, key: str, version: str = NEW, *, location: str | None = "default", **output) -> None:
        where = f"out/{key}@{version}" if location == "default" else location
        self.records.append(
            LedgerRecord.done(SOURCE, Stage.CHUNK, key, version, code_version="chunk-1", output_location=where)
        )
        if where:
            self.outputs[where] = _chunk_output(key, version, **output)

    def read(self, location: str) -> ChunkOutput:
        try:
            return self.outputs[location]
        except KeyError:
            raise OutputMissingError(location) from None


class FakeExtractor:
    """Fake model: one proposition per chunk named after its text, and a rejection for a chunk with `fail_on`."""

    def __init__(self, fail_on: str | None = None, empty: bool = False):
        self.calls: list[list[str]] = []
        self.fail_on = fail_on
        self.empty = empty

    def __call__(self, nodes):
        self.calls.append([n.text for n in nodes])
        if self.fail_on and any(self.fail_on in n.text for n in nodes):
            raise DocumentExtractionError("a chunk is over the limit")
        return [[] if self.empty else ["Title", f"{n.text} proposed"] for n in nodes]


@pytest.fixture
def world():
    return World()


@pytest.fixture
def ledger(tmp_path):
    return LocalLedger(tmp_path / "ledger")


@pytest.fixture
def writer():
    return InMemoryWriter()


def _run(world, ledger, writer, extractor=None, **options):
    return run_propositions_stage(
        source=SOURCE,
        chunk_records=world.records,
        ledger=ledger,
        writer=writer,
        output_root="s3://graph-raw/propositions",
        extract=extractor or FakeExtractor(),
        fingerprint=FINGERPRINT,
        code_version="prop-1",
        read_output=world.read,
        options=RunOptions(**options),
    )


def _records(ledger):
    return {r.document_key: r for r in ledger.records(SOURCE, Stage.PROPOSITIONS)}


def test_a_document_is_written_with_its_propositions_on_each_chunk(world, ledger, writer):
    world.add("files/a.pdf")

    summary = _run(world, ledger, writer)

    payload = writer.written[f"{SOURCE}/files/a.pdf.json"]
    assert [c["metadata"][PROPOSITIONS_METADATA_KEY] for c in payload["chunks"]] == [
        ["Title", "One. proposed"],
        ["Title", "Two. proposed"],
    ]
    assert (summary.done, summary.chunks, summary.propositions) == (1, 2, 4)


def test_the_output_says_what_made_it(world, ledger, writer):
    world.add("files/a.pdf")

    _run(world, ledger, writer)

    payload = writer.written[f"{SOURCE}/files/a.pdf.json"]
    assert (payload["key"], payload["version"], payload["fingerprint"], payload["code_version"]) == (
        "files/a.pdf",
        NEW,
        FINGERPRINT,
        "prop-1",
    )
    assert payload["proposed_at"]


def test_the_chunks_keep_their_ids_and_other_metadata(world, ledger, writer):
    world.add("files/a.pdf", department="Home Office")

    _run(world, ledger, writer)

    chunk = writer.written[f"{SOURCE}/files/a.pdf.json"]["chunks"][0]
    assert (chunk["id_"], chunk["text"], chunk["metadata"]["department_name"]) == (
        "files/a.pdf#0",
        "One.",
        "Home Office",
    )


def test_it_records_the_document_as_done_where_it_wrote_it(world, ledger, writer):
    world.add("files/a.pdf")

    _run(world, ledger, writer)

    record = _records(ledger)["files/a.pdf"]
    assert (record.status, record.version, record.code_version) == (Status.DONE, NEW, "prop-1")
    assert record.output_location == f"s3://graph-raw/propositions/{SOURCE}/files/a.pdf.json"


def test_a_failed_write_records_nothing(world, ledger):
    class FailingWriter(InMemoryWriter):
        def write(self, key, payload):
            raise OSError("disk full")

    world.add("files/a.pdf")

    with pytest.raises(OSError):
        _run(world, ledger, FailingWriter())

    assert _records(ledger) == {}


class TestWhatIsPending:
    def test_a_document_already_done_is_not_asked_again(self, world, ledger, writer):
        world.add("files/a.pdf")
        _run(world, ledger, writer)
        extractor = FakeExtractor()

        summary = _run(world, ledger, writer, extractor)

        assert (summary.already_done, summary.attempted, extractor.calls) == (1, 0, [])

    def test_a_new_version_is_done_again_and_the_old_record_stays(self, world, ledger, writer):
        world.add("files/a.pdf", OLD)
        _run(world, ledger, writer)
        world.add("files/a.pdf", NEW)

        summary = _run(world, ledger, writer)

        assert summary.done == 1
        assert {r.version for r in ledger.records(SOURCE, Stage.PROPOSITIONS)} == {OLD, NEW}
        assert writer.written[f"{SOURCE}/files/a.pdf.json"]["version"] == NEW

    def test_only_the_newest_chunk_version_is_used(self, world, ledger, writer):
        world.add("files/a.pdf", OLD)
        world.add("files/a.pdf", NEW)

        summary = _run(world, ledger, writer)

        assert (summary.chunk_done, summary.attempted) == (1, 1)

    def test_newest_documents_go_first_and_the_limit_counts_attempts(self, world, ledger, writer):
        world.add("files/old.pdf", OLD)
        world.add("files/new.pdf", NEW)

        summary = _run(world, ledger, writer, limit=1)

        assert list(writer.written) == [f"{SOURCE}/files/new.pdf.json"]
        assert summary.attempted == 1

    def test_a_failed_document_is_skipped_until_retry_failed(self, world, ledger, writer):
        world.add("files/a.pdf")
        _run(world, ledger, writer, FakeExtractor(empty=True))

        skipped = _run(world, ledger, writer)
        retried = _run(world, ledger, writer, retry_failed=True)

        assert (skipped.attempted, retried.done) == (0, 1)
        assert _records(ledger)["files/a.pdf"].status is Status.DONE

    def test_a_chunk_record_with_no_output_location_is_counted_and_not_recorded(self, world, ledger, writer):
        world.add("files/legacy.pdf", location=None)

        summary = _run(world, ledger, writer)

        assert (summary.chunk_done, summary.no_chunk_output, summary.attempted) == (1, 1, 0)
        assert _records(ledger) == {}

    def test_a_missing_chunk_output_is_counted_and_not_recorded(self, world, ledger, writer):
        world.add("files/a.pdf")
        del world.outputs[f"out/files/a.pdf@{NEW}"]

        summary = _run(world, ledger, writer)

        assert (summary.chunk_missing, summary.attempted) == (["files/a.pdf"], 0)
        assert _records(ledger) == {}

    def test_a_chunk_output_at_another_version_is_counted_and_not_recorded(self, world, ledger, writer):
        world.add("files/a.pdf", NEW)
        world.outputs[f"out/files/a.pdf@{NEW}"] = _chunk_output("files/a.pdf", OLD)

        summary = _run(world, ledger, writer)

        assert (summary.chunk_missing, summary.attempted) == (["files/a.pdf"], 0)
        assert _records(ledger) == {}


class TestFailures:
    def test_a_chunk_the_model_rejects_fails_only_its_document(self, world, ledger, writer):
        world.add("files/bad.pdf", NEW, texts=("BAD one.",))
        world.add("files/good.pdf", OLD)

        summary = _run(world, ledger, writer, FakeExtractor(fail_on="BAD"))

        assert (summary.done, summary.failed) == (1, [("files/bad.pdf", "a chunk is over the limit")])
        assert f"{SOURCE}/files/bad.pdf.json" not in writer.written
        assert _records(ledger)["files/bad.pdf"].reason == "a chunk is over the limit"

    def test_a_document_with_no_propositions_at_all_fails(self, world, ledger, writer):
        world.add("files/a.pdf")

        summary = _run(world, ledger, writer, FakeExtractor(empty=True))

        assert summary.failed == [("files/a.pdf", "no propositions")]
        assert writer.written == {}

    def test_any_other_error_stops_the_run_and_records_nothing(self, world, ledger, writer):
        world.add("files/a.pdf")

        def extractor(nodes):
            raise ConnectionError("login expired")

        with pytest.raises(ConnectionError):
            _run(world, ledger, writer, extractor)

        assert _records(ledger) == {}

    def test_an_extractor_that_returns_the_wrong_number_of_results_stops_the_run(self, world, ledger, writer):
        world.add("files/a.pdf")

        with pytest.raises(RuntimeError, match="results for"):
            _run(world, ledger, writer, lambda nodes: [])

        assert _records(ledger) == {}


class TestDepartments:
    def _two_departments(self, world):
        world.add("files/hmrc.pdf", "2026-11-03T00:00:00Z", department="HM Revenue and Customs")
        world.add("files/dft.pdf", "2026-11-02T00:00:00Z", department="Department for Transport")

    def test_only_the_chosen_departments_are_done_and_the_rest_are_counted(self, world, ledger, writer):
        self._two_departments(world)

        summary = _run(world, ledger, writer, departments=("Department for Transport",))

        assert list(writer.written) == [f"{SOURCE}/files/dft.pdf.json"]
        assert (summary.attempted, summary.other_department) == (1, 1)

    def test_names_match_ignoring_case_spaces_and_the(self, world, ledger, writer):
        world.add("files/a.pdf", department="The Home Office")

        assert _run(world, ledger, writer, departments=("  home   OFFICE",)).done == 1

    def test_other_departments_do_not_count_towards_the_limit(self, world, ledger, writer):
        self._two_departments(world)

        summary = _run(world, ledger, writer, departments=("Department for Transport",), limit=1)

        assert (summary.done, summary.other_department) == (1, 1)

    def test_a_document_with_no_department_is_left_out(self, world, ledger, writer):
        world.add("files/a.pdf", department="")

        summary = _run(world, ledger, writer, departments=("HMRC",))

        assert (summary.attempted, summary.other_department) == (0, 1)


class TestEstimate:
    def _estimate(self, world, ledger, **options):
        return estimate_propositions_run(
            source=SOURCE,
            chunk_records=world.records,
            ledger=ledger,
            read_output=world.read,
            options=RunOptions(**options),
        )

    def test_it_counts_the_chunks_a_run_would_send(self, world, ledger, writer):
        world.add("files/a.pdf")
        world.add("files/b.pdf", OLD, texts=("One.", "Two.", "Three."))
        extractor = FakeExtractor()
        estimate = self._estimate(world, ledger)

        _run(world, ledger, writer, extractor)

        assert estimate.chunks == sum(len(call) for call in extractor.calls) == 5
        assert estimate.summary.attempted == 2

    def test_it_counts_each_chunk_with_the_prompt_around_it(self, world, ledger):
        world.add("files/a.pdf", texts=("12345",))

        estimate = self._estimate(world, ledger)

        assert estimate.characters == 5 + len(PROMPT_TEMPLATE)

    def test_it_writes_and_records_nothing(self, world, ledger, writer):
        world.add("files/a.pdf")

        self._estimate(world, ledger)

        assert writer.written == {} and _records(ledger) == {}

    def test_it_follows_the_limit_the_departments_and_what_is_already_done(self, world, ledger, writer):
        world.add("files/a.pdf", "2026-11-03T00:00:00Z", department="HMRC")
        world.add("files/b.pdf", "2026-11-02T00:00:00Z", department="HMRC")
        world.add("files/c.pdf", "2026-11-01T00:00:00Z", department="Home Office")
        _run(world, ledger, writer, limit=1)

        summary = self._estimate(world, ledger, departments=("HMRC",)).summary

        assert (summary.already_done, summary.attempted, summary.other_department) == (1, 1, 1)

    def test_tokens_and_cost_are_rough_figures_from_the_counts(self):
        estimate = PropositionsEstimate(PropositionsRunSummary(), chunks=10, characters=4_000_000)

        assert estimate.input_tokens == 1_000_000
        assert estimate.output_tokens == 300_000
        dollars = 1000 * INPUT_PRICE_PER_1000_TOKENS_USD + 300 * OUTPUT_PRICE_PER_1000_TOKENS_USD
        assert estimate.cost_gbp == pytest.approx(dollars * GBP_PER_USD)
