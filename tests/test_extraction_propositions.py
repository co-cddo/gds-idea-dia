"""Tests for dia.extraction.propositions."""

import pytest
from botocore.exceptions import ClientError
from graphrag_toolkit.lexical_graph.errors import ModelError
from llama_index.core.llms import CompletionResponse, CustomLLM, LLMMetadata
from llama_index.core.schema import NodeRelationship, TextNode
from pydantic import PrivateAttr

from dia.chunking.nodes import build_chunks
from dia.config import ExtractionConfig
from dia.extraction.errors import DocumentExtractionError
from dia.extraction.propositions import PropositionExtractor
from dia.pipeline.models import TextExtractionOutput


class FakeLLM(CustomLLM):
    """A model that answers from `answer(prompt)`, and keeps the prompts it was sent."""

    _answer = PrivateAttr()
    _prompts: list = PrivateAttr(default_factory=list)

    def __init__(self, answer):
        super().__init__()
        self._answer = answer
        self._prompts = []

    @property
    def prompts(self) -> list[str]:
        return self._prompts

    @property
    def metadata(self) -> LLMMetadata:
        return LLMMetadata(model_name="fake", is_chat_model=False)

    def complete(self, prompt, formatted=False, **kwargs):
        self._prompts.append(prompt)
        return CompletionResponse(text=self._answer(prompt))

    def stream_complete(self, prompt, formatted=False, **kwargs):
        raise NotImplementedError


def _nodes(*texts: str, department: str = "HMRC") -> list[TextNode]:
    """Chunk nodes as the chunk stage writes and the next stage reads them back."""
    output = TextExtractionOutput(
        key="files/a.pdf",
        source_name="src",
        content_type="application/pdf",
        version="2026-11-24T10:15:00Z",
        text=" ".join(texts),
        chars=10,
        metadata={"department_name": department},
        extracted_at="2026-12-04T09:00:00+00:00",
        code_version="text-1",
    )
    return [TextNode.from_dict(node.to_dict()) for node in build_chunks(output, texts)]


def _answer_by_chunk(prompt: str) -> str:
    for word in ("alpha", "bravo", "charlie"):
        if word in prompt.lower().split("the text")[-1]:
            return f"Title of {word}\n{word.title()} is first.\n{word.title()} is second."
    return "Title\nNothing here."


def _extractor(answer=_answer_by_chunk, **config) -> tuple[PropositionExtractor, FakeLLM]:
    llm = FakeLLM(answer)
    return PropositionExtractor(llm=llm, config=ExtractionConfig(enable_cache=False, **config)), llm


class TestPropose:
    def test_each_chunk_gets_its_own_propositions_in_order(self):
        extractor, _ = _extractor(extraction_num_threads_per_worker=3)

        result = extractor(_nodes("Alpha text.", "Bravo text.", "Charlie text."))

        assert [p[1] for p in result] == ["Alpha is first.", "Bravo is first.", "Charlie is first."]

    def test_the_title_stays_first(self):
        extractor, _ = _extractor()

        (propositions,) = extractor(_nodes("Alpha text."))

        assert propositions[0] == "Title of alpha"

    def test_a_repeated_line_is_kept_once(self):
        extractor, _ = _extractor(answer=lambda prompt: "Title\nSame.\nSame.\nOther.")

        (propositions,) = extractor(_nodes("Alpha text."))

        assert propositions == ["Title", "Same.", "Other."]

    def test_the_prompt_carries_the_chunk_text_and_the_document_metadata(self):
        extractor, llm = _extractor()

        extractor(_nodes("Alpha text.", department="Home Office"))

        assert "Alpha text." in llm.prompts[0]
        assert "Home Office" in llm.prompts[0]

    def test_no_chunks_make_no_call(self):
        extractor, llm = _extractor()

        assert extractor([]) == []
        assert llm.prompts == []


class TestErrors:
    @staticmethod
    def _raises(code: str):
        def answer(prompt: str) -> str:
            raise ClientError({"Error": {"Code": code, "Message": "nope"}}, "Converse")

        return answer

    def test_a_text_the_model_rejects_fails_the_document(self):
        extractor, _ = _extractor(answer=self._raises("ValidationException"))

        with pytest.raises(DocumentExtractionError, match="nope"):
            extractor(_nodes("Alpha text."))

    def test_any_other_model_error_is_not_hidden(self):
        extractor, _ = _extractor(answer=self._raises("ThrottlingException"))

        with pytest.raises(ModelError):
            extractor(_nodes("Alpha text."))

    def test_an_error_that_is_not_from_bedrock_is_not_hidden(self):
        def answer(prompt: str) -> str:
            raise ConnectionError("network down")

        extractor, _ = _extractor(answer=answer)

        with pytest.raises(ModelError):
            extractor(_nodes("Alpha text."))


class TestCache:
    def test_asking_again_for_the_same_chunk_does_not_call_the_model(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        llm = FakeLLM(_answer_by_chunk)
        extractor = PropositionExtractor(llm=llm, config=ExtractionConfig(enable_cache=True))

        first = extractor(_nodes("Alpha text."))
        second = extractor(_nodes("Alpha text."))

        assert first == second
        assert len(llm.prompts) == 1
        assert list((tmp_path / "cache" / "llm").glob("*.txt"))

    def test_with_the_cache_off_nothing_is_written(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        extractor, llm = _extractor()

        extractor(_nodes("Alpha text."))
        extractor(_nodes("Alpha text."))

        assert len(llm.prompts) == 2
        assert not (tmp_path / "cache").exists()


class TestFingerprint:
    def test_it_follows_the_settings_and_the_prompt(self):
        config = ExtractionConfig(enable_cache=False)

        assert (
            PropositionExtractor(llm=FakeLLM(_answer_by_chunk), config=config).fingerprint
            != PropositionExtractor(
                llm=FakeLLM(_answer_by_chunk), config=config, prompt_template="Other {text} {source_info}"
            ).fingerprint
        )


class TestBatchParity:
    """A batch job sends `render(node)` and reads the answer with `parse`: both must match the on-demand path."""

    def test_render_is_what_the_model_is_sent_on_demand(self):
        extractor, llm = _extractor()
        (node,) = _nodes("Alpha text.", department="Home Office")

        extractor([node])

        assert extractor.render(node) == llm.prompts[0]

    def test_render_is_the_message_a_bedrock_chat_model_would_send(self):
        from unittest.mock import MagicMock

        from llama_index.core import PromptTemplate
        from llama_index.llms.bedrock_converse import BedrockConverse

        from dia.extraction.propositions import PROMPT_TEMPLATE

        extractor, _ = _extractor()
        (node,) = _nodes("Alpha text.", department="Home Office")
        source_info = "\n".join(str(v) for v in node.relationships[NodeRelationship.SOURCE].metadata.values())
        llm = BedrockConverse(model="eu.anthropic.claude-sonnet-4-6", client=MagicMock())

        (message,) = llm._get_messages(PromptTemplate(PROMPT_TEMPLATE), text=node.text, source_info=source_info)

        assert extractor.render(node) == message.content

    def test_render_has_the_chunk_and_its_documents_metadata(self):
        extractor, _ = _extractor()
        (node,) = _nodes("Alpha text.", department="Home Office")

        prompt = extractor.render(node)

        assert "Alpha text." in prompt and "Home Office" in prompt
        assert "{text}" not in prompt and "{source_info}" not in prompt

    def test_a_chunk_with_no_source_has_no_source_info(self):
        extractor, _ = _extractor()

        assert "Alpha text." in extractor.render(TextNode(text="Alpha text."))

    @pytest.mark.parametrize(
        "answer",
        ["Title\nOne.\nTwo.", "Title\n\nOne.\nOne.\nTwo.\n", "", "\n\n", "  padded  \nline"],
    )
    def test_parse_gives_what_the_on_demand_path_gives(self, answer):
        extractor, _ = _extractor(answer=lambda prompt: answer)

        (on_demand,) = extractor(_nodes("Alpha text."))

        assert PropositionExtractor.parse(answer) == on_demand

    def test_parse_keeps_order_and_drops_repeats_and_blank_lines(self):
        assert PropositionExtractor.parse("Title\n\nB.\nA.\nB.\n") == ["Title", "B.", "A."]
