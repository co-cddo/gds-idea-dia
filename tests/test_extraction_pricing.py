"""Tests for dia.extraction.pricing."""

import pytest

from dia.chunking.embedder import CHARS_PER_TOKEN, GBP_PER_USD
from dia.extraction import pricing


def test_tokens_are_characters_over_the_usual_characters_per_token():
    assert pricing.input_tokens(4_000) == 4_000 // CHARS_PER_TOKEN


def test_cost_adds_input_and_output_at_their_own_prices_in_pounds():
    dollars = 2 * pricing.INPUT_PRICE_PER_1000_TOKENS_USD + 1 * pricing.OUTPUT_PRICE_PER_1000_TOKENS_USD

    assert pricing.cost_gbp(2_000, 1_000) == pytest.approx(dollars * GBP_PER_USD)
