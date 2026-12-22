"""The topics stage as a batch stage must ask and write exactly what the on-demand stage does."""

from dataclasses import asdict

from llama_index.core.llms import CompletionResponse, CustomLLM, LLMMetadata
from pydantic import PrivateAttr

from dia.config import ExtractionConfig
from dia.extraction.batch import JobRef, JobState, JobStatus, Submission
from dia.extraction.propositions import PROPOSITIONS_METADATA_KEY
from dia.extraction.topics import TOPICS_METADATA_KEY, ChunkTopicExtractor
from dia.pipeline.batch_stage import run_batch_stage
from dia.pipeline.models import PropositionsOutput, TopicsOutput
from dia.pipeline.topics_batch import topics_spec
from dia.pipeline.topics_stage import run_topics_stage
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status
from dia.writers import InMemoryWriter

SOURCE = "gats_business_cases"
VERSION = "2026-11-24T10:15:00Z"
CLASSES = ["Government Departments", "Programme"]
ANSWER = """topic: Funding

  entities:

    HMRC|Government Departments
    Digital Programme|Programme

  proposition: HMRC funds the Digital Programme.

    entity-entity relationships:
    HMRC|FUNDS|Digital Programme
"""


class FakeLLM(CustomLLM):
    """Answers every prompt with the same topics, and keeps the prompts it was sent."""

    _prompts: list = PrivateAttr(default_factory=list)

    def __init__(self):
        super().__init__()
        self._prompts = []

    @property
    def prompts(self):
        return self._prompts

    @property
    def metadata(self) -> LLMMetadata:
        return LLMMetadata(model_name="fake", is_chat_model=False)

    def complete(self, prompt, formatted=False, **kwargs):
        self._prompts.append(prompt)
        return CompletionResponse(text=ANSWER)

    def stream_complete(self, prompt, formatted=False, **kwargs):
        raise NotImplementedError


def _propositions_output() -> PropositionsOutput:
    chunks = [
        {
            "id_": f"files/a.pdf#{i}",
            "text": f"Chunk {i} text.",
            "metadata": {"department_name": "HMRC", PROPOSITIONS_METADATA_KEY: ["Title", f"Fact {i}."]},
            "relationships": {},
            "class_name": "TextNode",
        }
        for i in range(2)
    ]
    return PropositionsOutput(
        key="files/a.pdf",
        source_name=SOURCE,
        version=VERSION,
        fingerprint="p",
        code_version="p",
        proposed_at="t",
        chunks=chunks,
    )


class AnsweringBatch:
    """A batch service that answers every submitted prompt as the model would, and finishes at once."""

    def __init__(self):
        self.prompts: list[str] = []
        self._answers: dict[str, str] = {}

    def submit(self, records):
        self.prompts += [r.prompt for r in records]
        self._answers = {r.record_id: ANSWER for r in records}
        return Submission(JobRef("arn:job/1", "manifest.json"), len(records), 0)

    def status(self, job):
        return JobStatus(JobState.FINISHED, None, "Completed")

    def collect(self, job):
        return self._answers


def test_the_batch_path_sends_the_same_prompts_and_writes_the_same_topics_as_the_on_demand_path(tmp_path):
    propositions = _propositions_output()
    upstream = LedgerRecord.done(
        SOURCE, Stage.PROPOSITIONS, "files/a.pdf", VERSION, code_version="p", output_location="loc"
    )
    config = ExtractionConfig(enable_cache=False)

    on_demand_llm, on_demand_writer = FakeLLM(), InMemoryWriter()
    run_topics_stage(
        source=SOURCE,
        propositions_records=[upstream],
        ledger=LocalLedger(tmp_path / "on-demand"),
        writer=on_demand_writer,
        output_root="out",
        extract=ChunkTopicExtractor(llm=on_demand_llm, config=config, entity_classifications=CLASSES),
        fingerprint="fp",
        code_version="v",
        read_output=lambda location: propositions,
    )

    extractor = ChunkTopicExtractor(llm=FakeLLM(), config=config, entity_classifications=CLASSES)
    batch, ledger, writer = AnsweringBatch(), LocalLedger(tmp_path / "batch"), InMemoryWriter()
    kwargs = {
        "spec": topics_spec(extractor, lambda location: propositions),
        "source": SOURCE,
        "upstream_records": [upstream],
        "ledger": ledger,
        "writer": writer,
        "output_root": "out",
        "batch": batch,
        "fingerprint": extractor.fingerprint,
        "code_version": "v",
    }
    run_batch_stage(**kwargs)
    assert [r.status for r in ledger.records(SOURCE, Stage.TOPICS)] == [Status.SUBMITTED]
    run_batch_stage(**kwargs)

    assert batch.prompts == on_demand_llm.prompts
    batch_chunks = writer.written[f"{SOURCE}/files/a.pdf.json"]["chunks"]
    on_demand_chunks = on_demand_writer.written[f"{SOURCE}/files/a.pdf.json"]["chunks"]
    assert [c["metadata"][TOPICS_METADATA_KEY] for c in batch_chunks] == [
        c["metadata"][TOPICS_METADATA_KEY] for c in on_demand_chunks
    ]
    assert [c["metadata"][PROPOSITIONS_METADATA_KEY] for c in batch_chunks] == [
        ["Title", "Fact 0."],
        ["Title", "Fact 1."],
    ]


def test_the_output_is_a_topics_output(tmp_path):
    propositions = _propositions_output()
    upstream = LedgerRecord.done(
        SOURCE, Stage.PROPOSITIONS, "files/a.pdf", VERSION, code_version="p", output_location="loc"
    )
    extractor = ChunkTopicExtractor(
        llm=FakeLLM(), config=ExtractionConfig(enable_cache=False), entity_classifications=CLASSES
    )
    writer = InMemoryWriter()
    kwargs = {
        "spec": topics_spec(extractor, lambda location: propositions),
        "source": SOURCE,
        "upstream_records": [upstream],
        "ledger": LocalLedger(tmp_path / "ledger"),
        "writer": writer,
        "output_root": "out",
        "batch": AnsweringBatch(),
        "fingerprint": extractor.fingerprint,
        "code_version": "v",
    }
    run_batch_stage(**kwargs)
    run_batch_stage(**kwargs)

    payload = writer.written[f"{SOURCE}/files/a.pdf.json"]
    assert set(payload) == set(asdict(TopicsOutput("k", "s", "v", "f", "c", "t", [])))
    assert payload["topics_extracted_at"] and payload["fingerprint"] == extractor.fingerprint
