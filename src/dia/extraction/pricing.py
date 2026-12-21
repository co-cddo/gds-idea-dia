"""Rough model prices, for the `--estimate` of the stages that call the model.

None of this is measured on this code. The prices are Claude Sonnet on demand, from the published list
price (check them against the Bedrock pricing page). Characters per token and the exchange rate are shared
with the chunk estimate.
"""

from dia.chunking.embedder import CHARS_PER_TOKEN, GBP_PER_USD

INPUT_PRICE_PER_1000_TOKENS_USD = 0.003
OUTPUT_PRICE_PER_1000_TOKENS_USD = 0.015


def input_tokens(characters: int) -> int:
    """Rough: characters over `CHARS_PER_TOKEN`."""
    return characters // CHARS_PER_TOKEN


def cost_gbp(input_token_count: int, output_token_count: int) -> float:
    """Rough: tokens at the model's on-demand prices (in US dollars), converted at a fixed rate."""
    dollars = (
        input_token_count / 1000 * INPUT_PRICE_PER_1000_TOKENS_USD
        + output_token_count / 1000 * OUTPUT_PRICE_PER_1000_TOKENS_USD
    )
    return dollars * GBP_PER_USD
