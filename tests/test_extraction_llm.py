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
