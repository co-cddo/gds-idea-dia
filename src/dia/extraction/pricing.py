"""Rough model prices, for the `--estimate` of the stages that call the model.

The prices are on-demand, in US dollars per 1,000 tokens, for the `eu.` inference profile that serves
`eu-west-2`, which is 10% above the global profile. They come from AWS's published Bedrock price list
(the `AmazonBedrockFoundationModels` offer file) and will drift: check them against the Bedrock pricing
page. Batch jobs cost half. Characters per token and the exchange rate are shared with the chunk estimate.
"""

from dataclasses import dataclass
from typing import get_args

from dia.chunking.embedder import CHARS_PER_TOKEN, GBP_PER_USD
from dia.config import ApprovedModel


@dataclass(frozen=True)
class ModelPrice:
    """What a model charges, in US dollars per 1,000 tokens."""

    input: float
    output: float


PRICES: dict[str, ModelPrice] = {
    "eu.anthropic.claude-sonnet-4-6": ModelPrice(input=0.0033, output=0.0165),
    "anthropic.claude-sonnet-4-5-20250929-v1:0": ModelPrice(input=0.0033, output=0.0165),
    "eu.anthropic.claude-opus-5": ModelPrice(input=0.0055, output=0.0275),
}

assert set(PRICES) == set(get_args(ApprovedModel)), "every approved model needs a price"  # noqa: S101


def input_tokens(characters: int) -> int:
    """Rough: characters over `CHARS_PER_TOKEN`."""
    return characters // CHARS_PER_TOKEN


def cost_gbp(model: str, input_token_count: int, output_token_count: int) -> float:
    """Rough: tokens at the model's on-demand prices (in US dollars), converted at a fixed rate.

    Raises:
        KeyError: If the model has no price in `PRICES`.
    """
    price = PRICES[model]
    dollars = input_token_count / 1000 * price.input + output_token_count / 1000 * price.output
    return dollars * GBP_PER_USD
