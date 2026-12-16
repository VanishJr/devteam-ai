"""Price table per model, in USD per million tokens.

The one place that knows prices. Used for cost reports and for the sweep cost guard,
which bounds a sweep by runs times token cap times output price:

    bound = cost_usd(model, input_tokens=0, output_tokens=runs * token_cap)

Where the prices come from: Anthropic's pricing page (`PRICES_SOURCE`), section "Model
pricing", columns "Base input tokens" and "Output tokens", checked on `PRICES_CHECKED`.
They are the standard rates of the Claude API. Change a price only from that page, and
the date with it.

What the table leaves out, and why that is safe for us:

- Claude Haiku 5.5 costs more for a prompt over 100,000 tokens (USD 0.50 input and 2.50
  output per million). No call of ours gets there: the token cap of a run, input
  included, is 30,000 (10,000 in the pilot). If the cap ever came near 100,000, the table
  would need the second set of prices.
- Cache writes and cache reads. Benchmark mode forbids prompt caching (docs/protocol.md,
  section 4), so every input token is priced at the base input price.
- Batch processing and US-only inference (`inference_geo`). The adapter uses neither.

A model without a price is an error, never free: a cost guard that priced it at zero
would let any sweep start.

Amounts are `Decimal`, so a sum of many small costs stays exact. A `Decimal` can be
compared with a float, such as the USD cap of the settings, but not added to one.

Requirements (docs/requirements.md): N5, N8.
"""

from dataclasses import dataclass
from decimal import Decimal

PRICES_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICES_CHECKED = "2026-12-16"  # the day the prices below were compared with the source

TOKENS_PER_MILLION = 1_000_000


class UnknownModelError(ValueError):
    """The price table has no price for a model."""


@dataclass(frozen=True)
class ModelPrice:
    """The price of one model in USD per million tokens, input and output separately."""

    input_usd_per_million: Decimal
    output_usd_per_million: Decimal


# By the model id the adapter sends, which is also the setting `model`.
PRICES: dict[str, ModelPrice] = {
    # The benchmark model (docs/protocol.md, section 4) and the second model of the pilot.
    "claude-haiku-5-5": ModelPrice(Decimal("0.10"), Decimal("0.50")),  # prompts to 100,000
    "claude-sonnet-5-5": ModelPrice(Decimal("2"), Decimal("10")),
}


def price_of(model: str) -> ModelPrice:
    """Return the price of `model`, a model id such as "claude-haiku-5-5".

    Raises `UnknownModelError` if the table has no price for it.
    """
    try:
        return PRICES[model]
    except KeyError:
        known = ", ".join(sorted(PRICES))
        raise UnknownModelError(
            f"no price for model {model!r}; devteam.llm.pricing has prices for: {known}"
        ) from None


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> Decimal:
    """Return what `input_tokens` and `output_tokens` of `model` cost, in USD.

    The counts are those of `TokenUsage`: input tokens read from a cache are part of
    `input_tokens` and are priced like every other input token.

    Raises `UnknownModelError` for a model without a price, and `ValueError` for a token
    count that is not an int of at least 0.
    """
    for name, value in (("input_tokens", input_tokens), ("output_tokens", output_tokens)):
        if type(value) is not int or value < 0:  # True is an int to Python, but not a count
            raise ValueError(f"{name} must be an int of at least 0, got {value!r}")
    price = price_of(model)
    total = (
        input_tokens * price.input_usd_per_million + output_tokens * price.output_usd_per_million
    )
    return total / TOKENS_PER_MILLION
