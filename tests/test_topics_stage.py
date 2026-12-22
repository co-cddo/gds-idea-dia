"""Tests for dia.pipeline.topics_stage."""

import pytest

from dia.extraction import pricing
from dia.extraction.errors import DocumentExtractionError
from dia.extraction.propositions import PROPOSITIONS_METADATA_KEY
from dia.extraction.topics import PROMPT_TEMPLATE, TOPICS_METADATA_KEY
from dia.pipeline.models import PropositionsOutput
from dia.pipeline.output_reader import OutputMissingError
from dia.pipeline.run_options import RunOptions
from dia.pipeline.topics_stage import TopicsEstimate, TopicsRunSummary, estimate_topics_run, run_topics_stage
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status
from dia.writers import InMemoryWriter

SOURCE = "gats_business_cases"
OLD, NEW = "2026-11-01T10:00:00Z", "2026-11-24T10:15:00Z"
FINGERPRINT = "1a2b3c4d"
MODEL = "eu.anthropic.claude-sonnet-4-6"
CLASSIFICATIONS = ["Programme", "Spend ID"]


def _propositions_output(
    key: str, version: str = NEW, department: str = "HMRC", texts=("One.", "Two.")
) -> PropositionsOutput:
    chunks = [
        {
            "id_": f"{key}#{i}",
            "text": text,
            "metadata": {
                "department_name": department,
                "key": key,
                PROPOSITIONS_METADATA_KEY: ["Title", f"{text} proposed"],
            },
            "relationships": {},
            "class_name": "TextNode",
        }
        for i, text in enumerate(texts)
    ]
    return PropositionsOutput(
        key=key,
        source_name=SOURCE,
        version=version,
        fingerprint="prop-fp",
        code_version="prop-1",
        proposed_at="2026-12-18T10:00:00+00:00",
        chunks=chunks,
    )


class World:
    """The propositions stage's records and outputs, as a reader and a record list."""

    def __init__(self):
        self.outputs: dict[str, PropositionsOutput] = {}
        self.records: list[LedgerRecord] = []

    def add(self, key: str, version: str = NEW, *, location: str | None = "default", **output) -> None:
        where = f"out/{key}@{version}" if location == "default" else location
        self.records.append(
            LedgerRecord.done(SOURCE, Stage.PROPOSITIONS, key, version, code_version="prop-1", output_location=where)
        )
        if where:
            self.outputs[where] = _propositions_output(key, version, **output)

    def read(self, location: str) -> PropositionsOutput:
        try:
            return self.outputs[location]
        except KeyError:
            raise OutputMissingError(location) from None


class Extractor:
    """Fake model: one topic per chunk named after its text, and a rejection for a chunk with `fail_on`."""

    def __init__(self, fail_on: str | None = None, empty: bool = False):
        self.calls: list[list[str]] = []
        self.fail_on = fail_on
        self.empty = empty

    def __call__(self, nodes):
        self.calls.append([n.text for n in nodes])
        if self.fail_on and any(self.fail_on in n.text for n in nodes):
            raise DocumentExtractionError("a chunk is over the limit")
        return [{"topics": [] if self.empty else [{"value": f"topic of {n.text}", "entities": []}]} for n in nodes]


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
    return run_topics_stage(
        source=SOURCE,
        propositions_records=world.records,
        ledger=ledger,
        writer=writer,
        output_root="s3://graph-raw/topics",
        extract=extractor or Extractor(),
        fingerprint=FINGERPRINT,
        code_version="topics-1",
        read_output=world.read,
        options=RunOptions(**options),
    )


def _records(ledger):
    return {r.document_key: r for r in ledger.records(SOURCE, Stage.TOPICS)}


def test_a_document_is_written_with_its_topics_on_each_chunk(world, ledger, writer):
    world.add("files/a.pdf")

    summary = _run(world, ledger, writer)

    payload = writer.written[f"{SOURCE}/files/a.pdf.json"]
    assert [c["metadata"][TOPICS_METADATA_KEY]["topics"][0]["value"] for c in payload["chunks"]] == [
        "topic of One.",
        "topic of Two.",
    ]
    assert (summary.done, summary.chunks, summary.topics) == (1, 2, 2)


def test_the_propositions_stay_on_each_chunk(world, ledger, writer):
    world.add("files/a.pdf")

    _run(world, ledger, writer)

    chunk = writer.written[f"{SOURCE}/files/a.pdf.json"]["chunks"][0]
    assert chunk["metadata"][PROPOSITIONS_METADATA_KEY] == ["Title", "One. proposed"]
    assert (chunk["id_"], chunk["metadata"]["department_name"]) == ("files/a.pdf#0", "HMRC")


def test_the_output_says_what_made_it(world, ledger, writer):
    world.add("files/a.pdf")

    _run(world, ledger, writer)

    payload = writer.written[f"{SOURCE}/files/a.pdf.json"]
    assert (payload["key"], payload["version"], payload["fingerprint"], payload["code_version"]) == (
        "files/a.pdf",
        NEW,
        FINGERPRINT,
        "topics-1",
    )
    assert payload["topics_extracted_at"]


def test_it_records_the_document_as_done_where_it_wrote_it(world, ledger, writer):
    world.add("files/a.pdf")

    _run(world, ledger, writer)

    record = _records(ledger)["files/a.pdf"]
    assert (record.status, record.version, record.code_version) == (Status.DONE, NEW, "topics-1")
    assert record.output_location == f"s3://graph-raw/topics/{SOURCE}/files/a.pdf.json"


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
        extractor = Extractor()

        summary = _run(world, ledger, writer, extractor)

        assert (summary.already_done, summary.attempted, extractor.calls) == (1, 0, [])

    def test_a_new_version_is_done_again_and_the_old_record_stays(self, world, ledger, writer):
        world.add("files/a.pdf", OLD)
        _run(world, ledger, writer)
        world.add("files/a.pdf", NEW)

        summary = _run(world, ledger, writer)

        assert summary.done == 1
        assert {r.version for r in ledger.records(SOURCE, Stage.TOPICS)} == {OLD, NEW}
        assert writer.written[f"{SOURCE}/files/a.pdf.json"]["version"] == NEW

    def test_only_the_newest_propositions_version_is_used(self, world, ledger, writer):
        world.add("files/a.pdf", OLD)
        world.add("files/a.pdf", NEW)

        summary = _run(world, ledger, writer)

        assert (summary.propositions_done, summary.attempted) == (1, 1)

    def test_newest_documents_go_first_and_the_limit_counts_attempts(self, world, ledger, writer):
        world.add("files/old.pdf", OLD)
        world.add("files/new.pdf", NEW)

        summary = _run(world, ledger, writer, limit=1)

        assert list(writer.written) == [f"{SOURCE}/files/new.pdf.json"]
        assert summary.attempted == 1

    def test_a_failed_document_is_skipped_until_retry_failed(self, world, ledger, writer):
        world.add("files/a.pdf")
        _run(world, ledger, writer, Extractor(empty=True))

        skipped = _run(world, ledger, writer)
        retried = _run(world, ledger, writer, retry_failed=True)

        assert (skipped.attempted, retried.done) == (0, 1)
        assert _records(ledger)["files/a.pdf"].status is Status.DONE

    def test_a_record_with_no_output_location_is_counted_and_not_recorded(self, world, ledger, writer):
        world.add("files/legacy.pdf", location=None)

        summary = _run(world, ledger, writer)

        assert (summary.propositions_done, summary.no_propositions_output, summary.attempted) == (1, 1, 0)
        assert _records(ledger) == {}

    def test_a_missing_propositions_output_is_counted_and_not_recorded(self, world, ledger, writer):
        world.add("files/a.pdf")
        del world.outputs[f"out/files/a.pdf@{NEW}"]

        summary = _run(world, ledger, writer)

        assert (summary.propositions_missing, summary.attempted) == (["files/a.pdf"], 0)
        assert _records(ledger) == {}

    def test_an_output_at_another_version_is_counted_and_not_recorded(self, world, ledger, writer):
        world.add("files/a.pdf", NEW)
        world.outputs[f"out/files/a.pdf@{NEW}"] = _propositions_output("files/a.pdf", OLD)

        summary = _run(world, ledger, writer)

        assert (summary.propositions_missing, summary.attempted) == (["files/a.pdf"], 0)
        assert _records(ledger) == {}

    def test_other_stages_records_of_the_same_document_do_not_count(self, world, ledger, writer):
        world.add("files/a.pdf")
        ledger.record([LedgerRecord.done(SOURCE, Stage.PROPOSITIONS, "files/a.pdf", NEW, code_version="x")])

        assert _run(world, ledger, writer).done == 1


class TestFailures:
    def test_a_chunk_the_model_rejects_fails_only_its_document(self, world, ledger, writer):
        world.add("files/bad.pdf", NEW, texts=("BAD one.",))
        world.add("files/good.pdf", OLD)

        summary = _run(world, ledger, writer, Extractor(fail_on="BAD"))

        assert (summary.done, summary.failed) == (1, [("files/bad.pdf", "a chunk is over the limit")])
        assert f"{SOURCE}/files/bad.pdf.json" not in writer.written
        assert _records(ledger)["files/bad.pdf"].reason == "a chunk is over the limit"

    def test_a_document_with_no_topics_at_all_fails(self, world, ledger, writer):
        world.add("files/a.pdf")

        summary = _run(world, ledger, writer, Extractor(empty=True))

        assert summary.failed == [("files/a.pdf", "no topics")]
        assert writer.written == {}

    def test_a_chunk_with_no_topics_is_kept_when_another_has_some(self, world, ledger, writer):
        world.add("files/a.pdf")

        def extractor(nodes):
            return [{"topics": []}, {"topics": [{"value": "t", "entities": []}]}]

        summary = _run(world, ledger, writer, extractor)

        assert (summary.done, summary.topics) == (1, 1)
        assert len(writer.written[f"{SOURCE}/files/a.pdf.json"]["chunks"]) == 2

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
    def _estimate(self, world, ledger, classifications=CLASSIFICATIONS, **options):
        return estimate_topics_run(
            source=SOURCE,
            model=MODEL,
            propositions_records=world.records,
            ledger=ledger,
            entity_classifications=classifications,
            read_output=world.read,
            options=RunOptions(**options),
        )

    def test_it_counts_the_chunks_a_run_would_send(self, world, ledger, writer):
        world.add("files/a.pdf")
        world.add("files/b.pdf", OLD, texts=("One.", "Two.", "Three."))
        extractor = Extractor()
        estimate = self._estimate(world, ledger)

        _run(world, ledger, writer, extractor)

        assert estimate.chunks == sum(len(call) for call in extractor.calls) == 5
        assert estimate.summary.attempted == 2

    def test_it_counts_each_chunks_propositions_with_the_prompt_and_classifications_around_them(self, world, ledger):
        world.add("files/a.pdf", texts=("12345",))

        estimate = self._estimate(world, ledger)

        propositions = len("Title\n12345 proposed")
        assert estimate.characters == propositions + len(PROMPT_TEMPLATE) + len("Programme\nSpend ID")

    def test_a_chunk_with_no_propositions_counts_its_own_text(self, world, ledger):
        world.add("files/a.pdf", texts=("12345",))
        for output in world.outputs.values():
            output.chunks[0]["metadata"][PROPOSITIONS_METADATA_KEY] = []

        estimate = self._estimate(world, ledger, classifications=[])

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
        estimate = TopicsEstimate(TopicsRunSummary(), chunks=10, characters=4_000_000, model=MODEL)

        assert estimate.input_tokens == 1_000_000
        assert estimate.output_tokens == 1_000_000
        assert estimate.cost_gbp == pytest.approx(pricing.cost_gbp(MODEL, 1_000_000, 1_000_000))
