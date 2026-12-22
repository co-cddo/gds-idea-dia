"""The propositions stage as a batch stage must ask and write exactly what the on-demand stage does."""

import json
from dataclasses import asdict

from llama_index.core.llms import CompletionResponse, CustomLLM, LLMMetadata
from pydantic import PrivateAttr

from dia.chunking.nodes import build_chunks
from dia.config import ExtractionConfig
from dia.extraction.batch import JobRef, JobState, JobStatus, Submission
from dia.extraction.propositions import PROPOSITIONS_METADATA_KEY, PropositionExtractor
from dia.pipeline.batch_stage import run_batch_stage
from dia.pipeline.models import ChunkOutput, PropositionsOutput, TextExtractionOutput
from dia.pipeline.propositions_batch import propositions_spec
from dia.pipeline.propositions_stage import run_propositions_stage
from dia.pipeline_ledger import LedgerRecord, LocalLedger, Stage, Status
from dia.writers import InMemoryWriter

SOURCE = "gats_business_cases"
VERSION = "2026-11-24T10:15:00Z"


class FakeLLM(CustomLLM):
    """Answers each prompt from its text, and keeps the prompts it was sent."""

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
        return CompletionResponse(text=answer_to(prompt))

    def stream_complete(self, prompt, formatted=False, **kwargs):
        raise NotImplementedError


def answer_to(prompt: str) -> str:
    """A model's answer that depends on the whole prompt, with a repeated line and a blank one to parse."""
    return f"Title {len(prompt)}\nFact one.\n\nFact one.\nFact two."


def _chunk_output() -> ChunkOutput:
    text = TextExtractionOutput(
        key="files/a.pdf",
        source_name=SOURCE,
        content_type="application/pdf",
        version=VERSION,
        text="Alpha. Bravo.",
        chars=13,
        metadata={"department_name": "Home Office"},
        extracted_at="t",
        code_version="text-1",
    )
    nodes = build_chunks(text, ["Alpha chunk text.", "Bravo chunk text."])
    return ChunkOutput(
        key="files/a.pdf",
        source_name=SOURCE,
        version=VERSION,
        fingerprint="c",
        code_version="c",
        chunked_at="t",
        chunks=[n.to_dict() for n in nodes],
    )


class AnsweringBatch:
    """A batch service that answers every submitted prompt as the model would, and finishes at once."""

    def __init__(self):
        self.prompts: list[str] = []
        self._answers: dict[str, str] = {}

    def submit(self, records):
        self.prompts += [r.prompt for r in records]
        self._answers = {r.record_id: answer_to(r.prompt) for r in records}
        return Submission(JobRef("arn:job/1", "manifest.json"), len(records), 0)

    def status(self, job):
        return JobStatus(JobState.FINISHED, None, "Completed")

    def collect(self, job):
        return self._answers


def test_the_batch_path_sends_the_same_prompts_and_writes_the_same_propositions_as_the_on_demand_path(tmp_path):
    chunks = _chunk_output()
    upstream = LedgerRecord.done(SOURCE, Stage.CHUNK, "files/a.pdf", VERSION, code_version="c", output_location="loc")
    config = ExtractionConfig(enable_cache=False)

    on_demand_llm = FakeLLM()
    on_demand_writer = InMemoryWriter()
    run_propositions_stage(
        source=SOURCE,
        chunk_records=[upstream],
        ledger=LocalLedger(tmp_path / "on-demand"),
        writer=on_demand_writer,
        output_root="out",
        extract=PropositionExtractor(llm=on_demand_llm, config=config),
        fingerprint="fp",
        code_version="v",
        read_output=lambda location: chunks,
    )

    extractor = PropositionExtractor(llm=FakeLLM(), config=config)
    batch, ledger, writer = AnsweringBatch(), LocalLedger(tmp_path / "batch"), InMemoryWriter()
    kwargs = {
        "spec": propositions_spec(extractor, lambda location: chunks),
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
    assert [r.status for r in ledger.records(SOURCE, Stage.PROPOSITIONS)] == [Status.SUBMITTED]
    run_batch_stage(**kwargs)

    assert batch.prompts == on_demand_llm.prompts
    batch_chunks = writer.written[f"{SOURCE}/files/a.pdf.json"]["chunks"]
    on_demand_chunks = on_demand_writer.written[f"{SOURCE}/files/a.pdf.json"]["chunks"]
    assert [c["metadata"][PROPOSITIONS_METADATA_KEY] for c in batch_chunks] == [
        c["metadata"][PROPOSITIONS_METADATA_KEY] for c in on_demand_chunks
    ]
    assert [c["id_"] for c in batch_chunks] == [c["id_"] for c in on_demand_chunks]


def test_the_output_is_a_propositions_output_the_topics_stage_can_read(tmp_path):
    chunks = _chunk_output()
    upstream = LedgerRecord.done(SOURCE, Stage.CHUNK, "files/a.pdf", VERSION, code_version="c", output_location="loc")
    extractor = PropositionExtractor(llm=FakeLLM(), config=ExtractionConfig(enable_cache=False))
    writer = InMemoryWriter()
    kwargs = {
        "spec": propositions_spec(extractor, lambda location: chunks),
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
    assert PropositionsOutput(**json.loads(json.dumps(payload))).key == "files/a.pdf"
    assert set(payload) == set(asdict(PropositionsOutput("k", "s", "v", "f", "c", "p", [])))
    assert payload["proposed_at"]
