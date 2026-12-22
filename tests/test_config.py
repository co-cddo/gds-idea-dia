"""Tests for dia.config — ExtractionConfig and ChunkingConfig."""

import pytest
from pydantic import ValidationError

from dia.config import ApprovedModel, ChunkingConfig, ExtractionConfig

# --- ChunkingConfig ---


def test_chunking_config_defaults():
    config = ChunkingConfig()

    assert config.sentence_chunk_size == 7900
    assert config.sentence_chunk_overlap == 100
    assert config.use_semantic_splitting is True
    assert config.semantic_buffer_size == 3
    assert config.semantic_breakpoint_threshold == 97


def test_chunking_config_no_semantic():
    config = ChunkingConfig(use_semantic_splitting=False)

    assert config.use_semantic_splitting is False
    assert config.sentence_chunk_size == 7900


def test_chunking_config_rejects_zero_chunk_size():
    with pytest.raises(ValidationError):
        ChunkingConfig(sentence_chunk_size=0)


def test_chunking_config_rejects_negative_overlap():
    with pytest.raises(ValidationError):
        ChunkingConfig(sentence_chunk_overlap=-1)


def test_chunking_config_rejects_threshold_over_100():
    with pytest.raises(ValidationError):
        ChunkingConfig(semantic_breakpoint_threshold=101)


def test_chunking_config_is_frozen():
    config = ChunkingConfig()
    with pytest.raises(ValidationError):
        config.sentence_chunk_size = 1000


# --- ExtractionConfig ---


def test_extraction_config_defaults():
    config = ExtractionConfig()

    assert config.extraction_model == "eu.anthropic.claude-sonnet-4-6"
    assert config.embeddings_model == "amazon.titan-embed-text-v2:0"
    assert config.region == "eu-west-2"
    assert config.extraction_batch_size == 20000
    assert config.extraction_num_workers == 1
    assert config.extraction_num_threads_per_worker == 2
    assert config.max_tokens == 42768
    assert config.temperature == 0.0
    assert config.read_timeout == 600
    assert config.enable_cache is True


def test_extraction_config_override():
    config = ExtractionConfig(
        extraction_model="anthropic.claude-sonnet-4-5-20250929-v1:0",
        extraction_batch_size=5000,
    )

    assert config.extraction_model == "anthropic.claude-sonnet-4-5-20250929-v1:0"
    assert config.extraction_batch_size == 5000


def test_extraction_config_rejects_unapproved_model():
    with pytest.raises(ValidationError):
        ExtractionConfig(extraction_model="eu.anthropic.claude-haiku-4-5-20251001-v1:0")


def test_extraction_config_rejects_zero_batch_size():
    with pytest.raises(ValidationError):
        ExtractionConfig(extraction_batch_size=0)


def test_extraction_config_rejects_zero_workers():
    with pytest.raises(ValidationError):
        ExtractionConfig(extraction_num_workers=0)


def test_extraction_config_rejects_negative_temperature():
    with pytest.raises(ValidationError):
        ExtractionConfig(temperature=-0.1)


def test_extraction_config_rejects_temperature_over_1():
    with pytest.raises(ValidationError):
        ExtractionConfig(temperature=1.1)


def test_extraction_config_temperature_none():
    config = ExtractionConfig(temperature=None)
    assert config.temperature is None


def test_extraction_config_is_frozen():
    config = ExtractionConfig()
    with pytest.raises(ValidationError):
        config.extraction_model = "something"


class TestChunkingFingerprint:
    MODEL = "amazon.titan-embed-text-v2:0"

    def test_same_settings_give_the_same_fingerprint(self):
        assert ChunkingConfig().fingerprint(self.MODEL) == ChunkingConfig().fingerprint(self.MODEL)
        assert len(ChunkingConfig().fingerprint(self.MODEL)) == 8

    @pytest.mark.parametrize(
        "change",
        [
            {"sentence_chunk_size": 4000},
            {"sentence_chunk_overlap": 50},
            {"semantic_buffer_size": 2},
            {"semantic_breakpoint_threshold": 90},
        ],
    )
    def test_any_setting_changes_the_fingerprint(self, change):
        assert ChunkingConfig(**change).fingerprint(self.MODEL) != ChunkingConfig().fingerprint(self.MODEL)

    def test_the_embeddings_model_changes_the_fingerprint(self):
        assert ChunkingConfig().fingerprint(self.MODEL) != ChunkingConfig().fingerprint("cohere.embed-v4:0")


class TestExtractionFingerprint:
    PROMPT = "Extract propositions from {text}"

    def test_same_settings_give_the_same_fingerprint(self):
        assert ExtractionConfig().fingerprint(self.PROMPT) == ExtractionConfig().fingerprint(self.PROMPT)
        assert len(ExtractionConfig().fingerprint(self.PROMPT)) == 8

    @pytest.mark.parametrize(
        "change",
        [
            {"extraction_model": "anthropic.claude-sonnet-4-5-20250929-v1:0"},
            {"temperature": 0.5},
            {"max_tokens": 1000},
        ],
    )
    def test_any_model_setting_changes_the_fingerprint(self, change):
        assert ExtractionConfig(**change).fingerprint(self.PROMPT) != ExtractionConfig().fingerprint(self.PROMPT)

    def test_the_prompt_changes_the_fingerprint(self):
        assert ExtractionConfig().fingerprint(self.PROMPT) != ExtractionConfig().fingerprint(self.PROMPT + " now")

    def test_a_setting_that_does_not_change_the_answer_does_not_change_the_fingerprint(self):
        assert ExtractionConfig(read_timeout=30).fingerprint(self.PROMPT) == ExtractionConfig().fingerprint(self.PROMPT)

    def test_extra_prompt_inputs_change_the_fingerprint(self):
        assert ExtractionConfig().fingerprint(self.PROMPT, "A", "B") != ExtractionConfig().fingerprint(self.PROMPT)

    def test_the_order_of_prompt_inputs_changes_the_fingerprint(self):
        assert ExtractionConfig().fingerprint(self.PROMPT, "A", "B") != ExtractionConfig().fingerprint(
            self.PROMPT, "B", "A"
        )


OPUS = "eu.anthropic.claude-opus-5"


class TestOpus:
    def test_opus_5_is_an_approved_model(self):
        assert ExtractionConfig(extraction_model=OPUS).extraction_model == OPUS

    def test_a_model_that_ignores_temperature_says_so(self):
        assert not ApprovedModel.OPUS_5.takes_temperature
        assert ApprovedModel.SONNET_4_6.takes_temperature

    def test_a_model_that_thinks_by_default_says_so(self):
        assert ApprovedModel.OPUS_5.thinks_by_default
        assert not ApprovedModel.SONNET_4_6.thinks_by_default

    def test_a_temperature_does_not_change_the_fingerprint_of_a_model_that_ignores_it(self):
        opus = ExtractionConfig(extraction_model=OPUS)

        assert opus.fingerprint("p") == ExtractionConfig(extraction_model=OPUS, temperature=0.7).fingerprint("p")

    def test_the_model_changes_the_fingerprint(self):
        assert ExtractionConfig(extraction_model=OPUS).fingerprint("p") != ExtractionConfig().fingerprint("p")

    def test_the_list_of_models_without_temperature_matches_llama_index(self):
        from unittest.mock import MagicMock

        from llama_index.llms.bedrock_converse import BedrockConverse

        for model in ApprovedModel:
            llm = BedrockConverse(model=model, client=MagicMock(), temperature=0.0, max_tokens=10)
            sent = "temperature" in llm._get_all_kwargs()
            assert sent == model.takes_temperature, model


class TestRequestTemperature:
    def test_a_model_that_takes_one_gets_it(self):
        assert ExtractionConfig(temperature=0.2).request_temperature() == 0.2

    def test_a_model_that_ignores_it_gets_none_whatever_is_set(self):
        assert ExtractionConfig(extraction_model=OPUS, temperature=0.7).request_temperature() is None

    def test_a_model_that_takes_one_needs_one_set(self):
        with pytest.raises(ValueError, match="temperature"):
            ExtractionConfig(temperature=None).request_temperature()
