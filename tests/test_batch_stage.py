"""Tests for dia.pipeline.batch_stage: collect the answers of earlier jobs, then submit a new one."""

import pytest

from dia.extraction.batch import BatchRecord, JobRef, JobState, JobStatus, Submission
from dia.pipeline.batch_stage import BatchStageSpec, run_batch_stage
from dia.pipeline.models import ChunkOutput
from dia.pipeline.output_reader import OutputMissingError
from dia.pipeline.run_options import RunOptions
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status
from dia.writers import InMemoryWriter

SOURCE = "gats_business_cases"
OLD, NEW = "2026-11-01T10:00:00Z", "2026-11-24T10:15:00Z"
KEY = "test::metadata"


def _spec(upstream) -> BatchStageSpec:
    return BatchStageSpec(
        stage=Stage.PROPOSITIONS,
        read_upstream=upstream.read,
        render=lambda node: f"PROMPT {node.text}",
        parse=lambda answer: [line for line in answer.split("\n") if line],
        count=len,
        metadata_key=KEY,
        nothing_reason="no propositions",
        make_output=lambda **fields: {**fields, "kind": "out"},
    )


def _chunk_output(key, version=NEW, department="HMRC", texts=("One.", "Two.")) -> ChunkOutput:
    chunks = [
        {
            "id_": f"{key}#{i}",
            "text": text,
            "metadata": {"department_name": department},
            "relationships": {},
            "class_name": "TextNode",
        }
        for i, text in enumerate(texts)
    ]
    return ChunkOutput(
        key=key, source_name=SOURCE, version=version, fingerprint="c", code_version="c", chunked_at="t", chunks=chunks
    )


class Upstream:
    def __init__(self):
        self.outputs: dict[str, ChunkOutput] = {}
        self.records: list[LedgerRecord] = []

    def add(self, key, version=NEW, *, location="default", **output):
        where = f"out/{key}@{version}" if location == "default" else location
        self.records.append(
            LedgerRecord.done(SOURCE, Stage.CHUNK, key, version, code_version="c", output_location=where)
        )
        if where:
            self.outputs[where] = _chunk_output(key, version, **output)

    def read(self, location):
        try:
            return self.outputs[location]
        except KeyError:
            raise OutputMissingError(location) from None


class FakeBatch:
    """Scripted Bedrock: remembers what was submitted, and answers `status` and `collect` from what a test sets."""

    def __init__(self):
        self.submitted: list[list[BatchRecord]] = []
        self.states: dict[str, JobStatus] = {}
        self.answers: dict[str, dict[str, str | None]] = {}
        self.collected: list[str] = []
        self.padding = 0

    def submit(self, records):
        self.submitted.append(list(records))
        arn = f"arn:job/{len(self.submitted)}"
        self.states[arn] = JobStatus(JobState.RUNNING, None, "InProgress")
        return Submission(JobRef(arn, f"manifest/{len(self.submitted)}.json"), len(records), self.padding)

    def status(self, job):
        return self.states[job.job_arn]

    def collect(self, job):
        self.collected.append(job.job_arn)
        return self.answers[job.job_arn]

    def finish(self, arn, answers):
        self.states[arn] = JobStatus(JobState.FINISHED, None, "Completed")
        self.answers[arn] = answers

    def end(self, arn, state=JobState.FAILED, bedrock_status="Failed", message="boom"):
        self.states[arn] = JobStatus(state, message, bedrock_status)


@pytest.fixture
def up():
    return Upstream()


@pytest.fixture
def ledger(tmp_path):
    return LocalLedger(tmp_path / "ledger")


@pytest.fixture
def writer():
    return InMemoryWriter()


@pytest.fixture
def batch():
    return FakeBatch()


def _run(up, ledger, writer, batch, **options):
    return run_batch_stage(
        spec=_spec(up),
        source=SOURCE,
        upstream_records=up.records,
        ledger=ledger,
        writer=writer,
        output_root="s3://graph-raw/propositions",
        batch=batch,
        fingerprint="fp-1",
        code_version="prop-1",
        options=RunOptions(**options),
    )


def _records(ledger):
    return {r.document_key: r for r in ledger.records(SOURCE, Stage.PROPOSITIONS)}


def _answers_for(key, n=2):
    return {f"{key}#{i}": f"Title {i}\nFact {i}." for i in range(n)}


class TestSubmit:
    def test_pending_documents_go_into_one_job_with_a_request_per_chunk(self, up, ledger, writer, batch):
        up.add("files/a.pdf")
        up.add("files/b.pdf", OLD, texts=("Three.",))

        summary = _run(up, ledger, writer, batch)

        (requests,) = batch.submitted
        assert [(r.record_id, r.prompt) for r in requests] == [
            ("files/a.pdf#0", "PROMPT One."),
            ("files/a.pdf#1", "PROMPT Two."),
            ("files/b.pdf#0", "PROMPT Three."),
        ]
        assert (summary.attempted, summary.submitted, summary.records, summary.job) == (2, 2, 3, "arn:job/1")

    def test_each_document_is_recorded_as_submitted_with_its_job(self, up, ledger, writer, batch):
        up.add("files/a.pdf")

        _run(up, ledger, writer, batch)

        record = _records(ledger)["files/a.pdf"]
        assert (record.status, record.version, record.job_arn) == (Status.SUBMITTED, NEW, "arn:job/1")
        assert (record.manifest_key, record.code_version) == ("manifest/1.json", "prop-1")

    def test_nothing_is_written_to_the_output_until_the_job_is_collected(self, up, ledger, writer, batch):
        up.add("files/a.pdf")

        _run(up, ledger, writer, batch)

        assert writer.written == {}

    def test_the_padding_comes_back_in_the_summary(self, up, ledger, writer, batch):
        up.add("files/a.pdf")
        batch.padding = 98

        assert _run(up, ledger, writer, batch).padding == 98

    def test_nothing_pending_submits_no_job(self, up, ledger, writer, batch):
        summary = _run(up, ledger, writer, batch)

        assert batch.submitted == [] and summary.job is None

    def test_newest_documents_go_first_and_the_limit_counts_documents(self, up, ledger, writer, batch):
        up.add("files/old.pdf", OLD)
        up.add("files/new.pdf", NEW)

        summary = _run(up, ledger, writer, batch, limit=1)

        assert [r.record_id for r in batch.submitted[0]] == ["files/new.pdf#0", "files/new.pdf#1"]
        assert summary.attempted == 1

    def test_a_submitted_document_is_not_submitted_again(self, up, ledger, writer, batch):
        up.add("files/a.pdf")
        _run(up, ledger, writer, batch)

        summary = _run(up, ledger, writer, batch)

        assert len(batch.submitted) == 1
        assert (summary.attempted, summary.already_done, summary.jobs_running, summary.waiting) == (0, 1, 1, 1)

    def test_a_new_version_of_a_submitted_document_is_submitted_again(self, up, ledger, writer, batch):
        up.add("files/a.pdf", OLD)
        _run(up, ledger, writer, batch)
        up.add("files/a.pdf", NEW)

        _run(up, ledger, writer, batch)

        assert len(batch.submitted) == 2

    def test_a_document_with_no_chunks_fails_and_is_left_out_of_the_job(self, up, ledger, writer, batch):
        up.add("files/empty.pdf", texts=())
        up.add("files/a.pdf", OLD)

        summary = _run(up, ledger, writer, batch)

        assert summary.failed == [("files/empty.pdf", "no chunks")]
        assert all("empty" not in r.record_id for r in batch.submitted[0])

    def test_if_only_empty_documents_are_pending_no_job_is_made(self, up, ledger, writer, batch):
        up.add("files/empty.pdf", texts=())

        _run(up, ledger, writer, batch)

        assert batch.submitted == []

    def test_a_job_bedrock_refuses_records_nothing(self, up, ledger, writer, batch):
        up.add("files/a.pdf")

        def refuse(records):
            raise RuntimeError("too many records")

        batch.submit = refuse

        with pytest.raises(RuntimeError):
            _run(up, ledger, writer, batch)

        assert _records(ledger) == {}


class TestWhatIsPending:
    def test_an_upstream_record_with_no_output_location_is_counted_and_left_alone(self, up, ledger, writer, batch):
        up.add("files/legacy.pdf", location=None)

        summary = _run(up, ledger, writer, batch)

        assert (summary.upstream_done, summary.no_upstream_output, summary.attempted) == (1, 1, 0)
        assert _records(ledger) == {}

    def test_a_missing_upstream_output_is_counted_and_not_recorded(self, up, ledger, writer, batch):
        up.add("files/a.pdf")
        del up.outputs[f"out/files/a.pdf@{NEW}"]

        summary = _run(up, ledger, writer, batch)

        assert (summary.upstream_missing, summary.attempted) == (["files/a.pdf"], 0)
        assert _records(ledger) == {}

    def test_an_upstream_output_at_another_version_is_counted_and_not_recorded(self, up, ledger, writer, batch):
        up.add("files/a.pdf", NEW)
        up.outputs[f"out/files/a.pdf@{NEW}"] = _chunk_output("files/a.pdf", OLD)

        summary = _run(up, ledger, writer, batch)

        assert (summary.upstream_missing, summary.attempted) == (["files/a.pdf"], 0)

    def test_only_the_newest_upstream_version_is_used(self, up, ledger, writer, batch):
        up.add("files/a.pdf", OLD)
        up.add("files/a.pdf", NEW)

        summary = _run(up, ledger, writer, batch)

        assert (summary.upstream_done, summary.attempted) == (1, 1)

    def test_a_failed_document_is_skipped_until_retry_failed(self, up, ledger, writer, batch):
        up.add("files/a.pdf")
        ledger.record(
            [LedgerRecord.failed(SOURCE, Stage.PROPOSITIONS, "files/a.pdf", NEW, code_version="x", reason="bad")]
        )

        skipped = _run(up, ledger, writer, batch)
        retried = _run(up, ledger, writer, batch, retry_failed=True)

        assert (skipped.attempted, retried.submitted) == (0, 1)

    def test_other_stages_records_do_not_count(self, up, ledger, writer, batch):
        up.add("files/a.pdf")
        ledger.record([LedgerRecord.done(SOURCE, Stage.TOPICS, "files/a.pdf", NEW, code_version="x")])

        assert _run(up, ledger, writer, batch).submitted == 1


class TestDepartments:
    def _two(self, up):
        up.add("files/hmrc.pdf", "2026-11-03T00:00:00Z", department="HM Revenue and Customs")
        up.add("files/dft.pdf", "2026-11-02T00:00:00Z", department="Department for Transport")

    def test_only_the_chosen_departments_are_submitted_and_the_rest_counted(self, up, ledger, writer, batch):
        self._two(up)

        summary = _run(up, ledger, writer, batch, departments=("Department for Transport",))

        assert set(_records(ledger)) == {"files/dft.pdf"}
        assert (summary.attempted, summary.other_department) == (1, 1)

    def test_other_departments_do_not_count_towards_the_limit(self, up, ledger, writer, batch):
        self._two(up)

        summary = _run(up, ledger, writer, batch, departments=("Department for Transport",), limit=1)

        assert (summary.submitted, summary.other_department) == (1, 1)

    def test_names_match_ignoring_case_spaces_and_the(self, up, ledger, writer, batch):
        up.add("files/a.pdf", department="The Home Office")

        assert _run(up, ledger, writer, batch, departments=("  home   OFFICE",)).submitted == 1


class TestCollect:
    def _submitted(self, up, ledger, writer, batch, *keys):
        for key in keys:
            up.add(key)
        _run(up, ledger, writer, batch)
        return "arn:job/1"

    def test_a_finished_job_is_written_and_only_then_recorded_done(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, _answers_for("files/a.pdf"))

        summary = _run(up, ledger, writer, batch)

        payload = writer.written[f"{SOURCE}/files/a.pdf.json"]
        assert [c["metadata"][KEY] for c in payload["chunks"]] == [["Title 0", "Fact 0."], ["Title 1", "Fact 1."]]
        record = _records(ledger)["files/a.pdf"]
        assert (record.status, record.job_arn, record.output_location) == (
            Status.DONE,
            None,
            f"s3://graph-raw/propositions/{SOURCE}/files/a.pdf.json",
        )
        assert (summary.jobs_finished, summary.collected) == (1, 1)

    def test_the_output_says_what_made_it(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, _answers_for("files/a.pdf"))

        _run(up, ledger, writer, batch)

        payload = writer.written[f"{SOURCE}/files/a.pdf.json"]
        assert (payload["key"], payload["version"], payload["fingerprint"], payload["code_version"]) == (
            "files/a.pdf",
            NEW,
            "fp-1",
            "prop-1",
        )
        assert payload["source_name"] == SOURCE

    def test_the_chunks_keep_their_ids_and_other_metadata(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, _answers_for("files/a.pdf"))

        _run(up, ledger, writer, batch)

        chunk = writer.written[f"{SOURCE}/files/a.pdf.json"]["chunks"][0]
        assert (chunk["id_"], chunk["metadata"]["department_name"]) == ("files/a.pdf#0", "HMRC")

    def test_each_job_is_collected_once_for_all_its_documents(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf", "files/b.pdf")
        batch.finish(arn, {**_answers_for("files/a.pdf"), **_answers_for("files/b.pdf")})

        summary = _run(up, ledger, writer, batch)

        assert batch.collected == [arn]
        assert (summary.collected, summary.jobs_finished) == (2, 1)

    def test_a_running_job_is_left_alone(self, up, ledger, writer, batch):
        self._submitted(up, ledger, writer, batch, "files/a.pdf")

        summary = _run(up, ledger, writer, batch)

        assert batch.collected == [] and writer.written == {}
        assert _records(ledger)["files/a.pdf"].status is Status.SUBMITTED
        assert (summary.jobs_running, summary.waiting) == (1, 1)

    @pytest.mark.parametrize(
        ("state", "bedrock_status"),
        [(JobState.FAILED, "Failed"), (JobState.FAILED, "Expired"), (JobState.FAILED, "Stopped")],
    )
    def test_a_job_that_did_not_finish_makes_its_documents_pending_and_they_go_into_a_new_job(
        self, up, ledger, writer, batch, state, bedrock_status
    ):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.end(arn, state, bedrock_status, "input not valid")

        summary = _run(up, ledger, writer, batch)

        assert summary.jobs_failed == [(arn, bedrock_status, "input not valid")]
        assert len(batch.submitted) == 2
        assert _records(ledger)["files/a.pdf"].job_arn == "arn:job/2"

    def test_a_chunk_with_no_answer_fails_its_document_and_nothing_is_written(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, {"files/a.pdf#0": "Title\nFact.", "files/a.pdf#1": None})

        summary = _run(up, ledger, writer, batch)

        assert summary.failed == [("files/a.pdf", "no answer for 1 of 2 chunks")]
        assert writer.written == {}
        assert _records(ledger)["files/a.pdf"].status is Status.FAILED

    def test_a_chunk_missing_from_the_answers_counts_as_no_answer(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, {"files/a.pdf#0": "Title\nFact."})

        assert _run(up, ledger, writer, batch).failed == [("files/a.pdf", "no answer for 1 of 2 chunks")]

    def test_one_bad_document_does_not_stop_the_others_in_its_job(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf", "files/b.pdf")
        batch.finish(arn, {**_answers_for("files/a.pdf"), "files/b.pdf#0": None, "files/b.pdf#1": None})

        summary = _run(up, ledger, writer, batch)

        assert (summary.collected, len(summary.failed)) == (1, 1)

    def test_answers_with_nothing_in_them_fail_the_document(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, {"files/a.pdf#0": "\n", "files/a.pdf#1": ""})

        summary = _run(up, ledger, writer, batch)

        assert summary.failed == [("files/a.pdf", "no propositions")]

    def test_a_failed_document_is_not_submitted_again_by_the_same_run(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, {"files/a.pdf#0": None, "files/a.pdf#1": None})

        _run(up, ledger, writer, batch)

        assert len(batch.submitted) == 1

    def test_a_document_that_changed_since_it_was_submitted_is_dropped_and_submitted_again(
        self, up, ledger, writer, batch
    ):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, _answers_for("files/a.pdf"))
        up.add("files/a.pdf", "2026-12-01T00:00:00Z")

        summary = _run(up, ledger, writer, batch)

        assert (summary.stale, summary.collected) == (1, 0)
        assert writer.written == {}
        assert len(batch.submitted) == 2
        assert _records(ledger)["files/a.pdf"].version == "2026-12-01T00:00:00Z"

    def test_a_failed_write_leaves_the_document_submitted_so_the_next_run_collects_it(self, up, ledger, batch):
        class FailingWriter(InMemoryWriter):
            def write(self, key, payload):
                raise OSError("disk full")

        arn = self._submitted(up, ledger, InMemoryWriter(), batch, "files/a.pdf")
        batch.finish(arn, _answers_for("files/a.pdf"))

        with pytest.raises(OSError):
            _run(up, ledger, FailingWriter(), batch)

        assert _records(ledger)["files/a.pdf"].status is Status.SUBMITTED

    def test_a_collected_job_is_not_collected_again(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, _answers_for("files/a.pdf"))
        _run(up, ledger, writer, batch)

        _run(up, ledger, writer, batch)

        assert batch.collected == [arn]

    def test_collecting_and_submitting_happen_in_one_run(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf")
        batch.finish(arn, _answers_for("files/a.pdf"))
        up.add("files/b.pdf", OLD)

        summary = _run(up, ledger, writer, batch)

        assert (summary.collected, summary.submitted) == (1, 1)
        assert _records(ledger)["files/b.pdf"].status is Status.SUBMITTED

    def test_the_limit_does_not_stop_a_finished_job_being_collected(self, up, ledger, writer, batch):
        arn = self._submitted(up, ledger, writer, batch, "files/a.pdf", "files/b.pdf")
        batch.finish(arn, {**_answers_for("files/a.pdf"), **_answers_for("files/b.pdf")})

        assert _run(up, ledger, writer, batch, limit=1).collected == 2
