"""Tests for dia.extraction.topics."""

import pytest
from botocore.exceptions import ClientError
from graphrag_toolkit.lexical_graph.errors import ModelError
from graphrag_toolkit.lexical_graph.indexing.model import TopicCollection
from llama_index.core.llms import CompletionResponse, CustomLLM, LLMMetadata
from llama_index.core.schema import TextNode
from pydantic import PrivateAttr

from dia.config import ExtractionConfig
from dia.extraction.errors import DocumentExtractionError
from dia.extraction.propositions import PROPOSITIONS_METADATA_KEY
from dia.extraction.topics import PROMPT_TEMPLATE, TOPICS_METADATA_KEY, ChunkTopicExtractor

CLASSIFICATIONS = ["Government Departments", "Programme", "Spend ID"]

ANSWER = """topic: Programme funding

  entities:

    HMRC|Government Departments
    Digital Programme|Programme

  proposition: HMRC funds the Digital Programme.

    entity-entity relationships:
    HMRC|FUNDS|Digital Programme

    entity-attributes:
    Digital Programme|COST|£4m
"""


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


def _node(text: str, propositions: list[str] | None = None) -> TextNode:
    metadata = {} if propositions is None else {PROPOSITIONS_METADATA_KEY: propositions}
    return TextNode(text=text, metadata=metadata)


def _extractor(answer=lambda prompt: ANSWER, **config) -> tuple[ChunkTopicExtractor, FakeLLM]:
    llm = FakeLLM(answer)
    return ChunkTopicExtractor(
        llm=llm, config=ExtractionConfig(enable_cache=False, **config), entity_classifications=CLASSIFICATIONS
    ), llm


class TestExtract:
    def test_each_chunk_gets_a_topic_collection_the_toolkit_can_read(self):
        extractor, _ = _extractor()

        (collection,) = extractor([_node("Chunk.", ["Title", "HMRC funds the Digital Programme."])])

        (topic,) = TopicCollection.model_validate(collection).topics
        assert topic.value == "Programme funding"
        assert {e.value: e.classification for e in topic.entities} == {
            "HMRC": "Government Departments",
            "Digital Programme": "Programme",
        }
        facts = [(f.subject.value, f.predicate.value) for f in topic.statements[0].facts]
        assert facts == [("HMRC", "FUNDS"), ("Digital Programme", "COST")]  # an attribute is a fact too

    def test_results_come_back_in_the_order_of_the_chunks(self):
        def answer(prompt: str) -> str:
            return ANSWER.replace("Programme funding", "Topic of " + ("ZZONE" if "ZZONE" in prompt else "ZZTWO"))

        extractor, _ = _extractor(answer=answer, extraction_num_threads_per_worker=2)

        result = extractor([_node("a", ["ZZONE."]), _node("b", ["ZZTWO."])])

        assert [r["topics"][0]["value"] for r in result] == ["Topic of ZZONE", "Topic of ZZTWO"]

    def test_the_prompt_carries_the_propositions_and_the_classifications(self):
        extractor, llm = _extractor()

        extractor([_node("The chunk text.", ["Title", "HMRC funds it."])])

        assert "HMRC funds it." in llm.prompts[0]
        assert "Programme" in llm.prompts[0] and "Spend ID" in llm.prompts[0]

    def test_a_chunk_with_no_propositions_is_read_from_its_own_text(self):
        extractor, llm = _extractor()

        extractor([_node("The chunk text.", [])])

        assert "The chunk text." in llm.prompts[0]

    def test_an_answer_with_no_topics_gives_an_empty_collection(self):
        extractor, _ = _extractor(answer=lambda prompt: "nothing useful")

        (collection,) = extractor([_node("a", ["x."])])

        assert not collection["topics"] or all(not t["entities"] for t in collection["topics"])

    def test_no_chunks_make_no_call(self):
        extractor, llm = _extractor()

        assert extractor([]) == []
        assert llm.prompts == []

    def test_the_result_is_kept_under_the_key_the_toolkit_reads(self):
        assert TOPICS_METADATA_KEY == "aws::graph::topics"


class TestErrors:
    @staticmethod
    def _raises(code: str):
        def answer(prompt: str) -> str:
            raise ClientError({"Error": {"Code": code, "Message": "nope"}}, "Converse")

        return answer

    def test_a_text_the_model_rejects_fails_the_document(self):
        extractor, _ = _extractor(answer=self._raises("ValidationException"))

        with pytest.raises(DocumentExtractionError, match="nope"):
            extractor([_node("a", ["x."])])

    def test_any_other_model_error_is_not_hidden(self):
        extractor, _ = _extractor(answer=self._raises("ThrottlingException"))

        with pytest.raises(ModelError):
            extractor([_node("a", ["x."])])


class TestFingerprint:
    def _fingerprint(self, classifications=CLASSIFICATIONS, prompt=PROMPT_TEMPLATE):
        return ChunkTopicExtractor(
            llm=FakeLLM(lambda p: ANSWER),
            config=ExtractionConfig(enable_cache=False),
            entity_classifications=classifications,
            prompt_template=prompt,
        ).fingerprint

    def test_it_follows_the_prompt(self):
        assert self._fingerprint() != self._fingerprint(prompt=PROMPT_TEMPLATE + " more")

    def test_it_follows_the_classifications(self):
        assert self._fingerprint() != self._fingerprint(classifications=[*CLASSIFICATIONS, "Bid Name"])

    def test_it_is_stable(self):
        assert self._fingerprint() == self._fingerprint()


class TestCache:
    def test_asking_again_for_the_same_chunk_does_not_call_the_model(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        llm = FakeLLM(lambda prompt: ANSWER)
        extractor = ChunkTopicExtractor(
            llm=llm, config=ExtractionConfig(enable_cache=True), entity_classifications=CLASSIFICATIONS
        )

        extractor([_node("a", ["x."])])
        extractor([_node("a", ["x."])])

        assert len(llm.prompts) == 1


class TestBatchParity:
    """A batch job sends `render(node)` and reads the answer with `parse`: both must match the on-demand path."""

    @pytest.mark.parametrize("propositions", [["Title", "HMRC funds it."], [], None])
    def test_render_is_what_the_model_is_sent_on_demand(self, propositions):
        extractor, llm = _extractor()
        node = _node("The chunk text.", propositions)

        extractor([node])

        assert extractor.render(node) == llm.prompts[0]

    def test_render_has_the_propositions_and_the_classifications_and_no_leftover_fields(self):
        extractor, _ = _extractor()

        prompt = extractor.render(_node("The chunk text.", ["Title", "HMRC funds it."]))

        assert "Title\nHMRC funds it." in prompt
        assert "Government Departments\nProgramme\nSpend ID" in prompt
        assert "{text}" not in prompt and "{preferred" not in prompt

    def test_a_chunk_with_no_propositions_is_asked_about_by_its_own_text(self):
        extractor, _ = _extractor()

        assert "The chunk text." in extractor.render(_node("The chunk text.", []))

    @pytest.mark.parametrize("answer", [ANSWER, "nothing useful", "", ANSWER + "\ngarbage line"])
    def test_parse_gives_what_the_on_demand_path_gives(self, answer):
        extractor, _ = _extractor(answer=lambda prompt: answer)

        (on_demand,) = extractor([_node("a", ["x."])])

        assert ChunkTopicExtractor.parse(answer) == on_demand

    def test_count_is_the_number_of_topics(self):
        assert ChunkTopicExtractor.count(ChunkTopicExtractor.parse(ANSWER)) == 1
        assert ChunkTopicExtractor.count(ChunkTopicExtractor.parse("nothing useful")) == 0
        assert ChunkTopicExtractor.count({}) == 0
