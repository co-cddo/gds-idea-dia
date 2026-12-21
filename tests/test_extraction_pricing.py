"""Tests for dia.extraction.pricing."""

from typing import get_args

import pytest

from dia.chunking.embedder import CHARS_PER_TOKEN, GBP_PER_USD
from dia.config import ApprovedModel
from dia.extraction import pricing

SONNET = "eu.anthropic.claude-sonnet-4-6"
OPUS = "eu.anthropic.claude-opus-5"


def test_tokens_are_characters_over_the_usual_characters_per_token():
    assert pricing.input_tokens(4_000) == 4_000 // CHARS_PER_TOKEN


def test_cost_adds_input_and_output_at_the_models_own_prices_in_pounds():
    price = pricing.PRICES[SONNET]

    assert pricing.cost_gbp(SONNET, 2_000, 1_000) == pytest.approx((2 * price.input + 1 * price.output) * GBP_PER_USD)


def test_every_approved_model_has_a_price():
    assert set(pricing.PRICES) == set(get_args(ApprovedModel))


def test_opus_costs_five_thirds_of_sonnet():
    assert pricing.cost_gbp(OPUS, 1_000_000, 500_000) == pytest.approx(
        pricing.cost_gbp(SONNET, 1_000_000, 500_000) * 5 / 3
    )


def test_a_model_with_no_price_is_an_error():
    with pytest.raises(KeyError):
        pricing.cost_gbp("not-a-model", 1, 1)
