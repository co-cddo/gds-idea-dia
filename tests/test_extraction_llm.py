"""Tests for dia.extraction.llm."""

from unittest.mock import MagicMock

import pytest
from llama_index.llms.bedrock_converse import BedrockConverse

from dia.config import ExtractionConfig
from dia.extraction.llm import build_llm, llm_client_config


class TestBuildLlm:
    def test_it_uses_the_configured_model_and_settings(self):
        config = ExtractionConfig(temperature=0.2, max_tokens=1000)

        llm = build_llm(config, MagicMock())

        assert isinstance(llm, BedrockConverse)
        assert (llm.model, llm.temperature, llm.max_tokens) == ("eu.anthropic.claude-sonnet-4-6", 0.2, 1000)

    def test_it_calls_through_the_client_it_is_given(self):
        client = MagicMock()

        assert build_llm(ExtractionConfig(), client)._client is client

    def test_a_missing_temperature_is_refused(self):
        with pytest.raises(ValueError, match="temperature"):
            build_llm(ExtractionConfig(temperature=None), MagicMock())


class TestClientConfig:
    def test_the_read_timeout_and_pool_follow_the_settings(self):
        config = llm_client_config(ExtractionConfig(read_timeout=30, extraction_num_threads_per_worker=3))

        assert (config.read_timeout, config.max_pool_connections) == (30, 3)


OPUS = "eu.anthropic.claude-opus-5"


class TestOpus:
    def test_it_builds_and_sends_no_temperature(self):
        llm = build_llm(ExtractionConfig(extraction_model=OPUS), MagicMock())

        assert llm.model == OPUS
        assert "temperature" not in llm._get_all_kwargs()

    def test_a_missing_temperature_is_fine_for_a_model_that_ignores_it(self):
        build_llm(ExtractionConfig(extraction_model=OPUS, temperature=None), MagicMock())

    def test_thinking_is_turned_off(self):
        assert build_llm(ExtractionConfig(extraction_model=OPUS), MagicMock()).thinking == {"type": "disabled"}

    def test_a_model_that_does_not_think_by_default_is_left_alone(self):
        assert build_llm(ExtractionConfig(), MagicMock()).thinking is None
