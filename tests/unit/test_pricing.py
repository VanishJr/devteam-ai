"""Tests for devteam.llm.pricing: the one price table and the cost of a token count."""

from datetime import date
from decimal import Decimal

import pytest

from devteam.config import Settings
from devteam.llm.pricing import (
    PRICES,
    PRICES_CHECKED,
    PRICES_SOURCE,
    ModelPrice,
    UnknownModelError,
    cost_usd,
    price_of,
)

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"


def test_the_two_pilot_models_have_an_input_and_an_output_price() -> None:
    # docs/protocol.md, section 5: the pilot runs Claude Haiku 5.5 and Claude Sonnet 5.5.
    assert price_of(HAIKU) == ModelPrice(Decimal("0.10"), Decimal("0.50"))
    assert price_of(SONNET) == ModelPrice(Decimal("2"), Decimal("10"))


def test_the_benchmark_model_of_the_settings_has_a_price() -> None:
    assert Settings.model_fields["model"].default in PRICES


def test_the_table_names_its_source_and_the_day_it_was_checked() -> None:
    assert PRICES_SOURCE.startswith("https://platform.claude.com/docs/")
    assert date.fromisoformat(PRICES_CHECKED) <= date.today()


def test_the_cost_is_tokens_times_the_price_per_million_input_and_output_apart() -> None:
    assert cost_usd(HAIKU, input_tokens=2_000_000, output_tokens=1_000_000) == Decimal("0.70")
    assert cost_usd(SONNET, input_tokens=300, output_tokens=100) == Decimal("0.0016")
    assert cost_usd(SONNET, input_tokens=0, output_tokens=0) == 0


def test_the_cost_guard_bound_of_the_proposal_comes_out_of_the_table() -> None:
    # Proposal, section 15: runs times token cap times output price.
    official_sweep = cost_usd(HAIKU, input_tokens=0, output_tokens=1_500 * 30_000)
    one_repetition_on_sonnet = cost_usd(SONNET, input_tokens=0, output_tokens=500 * 30_000)

    assert official_sweep == Decimal("22.50")
    assert one_repetition_on_sonnet == Decimal("150")
    assert official_sweep <= 25.0  # comparable with the float USD cap of the settings


@pytest.mark.parametrize(
    "model", ["claude-opus-5-5", "gemini-3-pro", "CLAUDE-HAIKU-5-5", "claude-haiku-5", ""]
)
def test_a_model_without_a_price_is_an_error_and_never_free(model: str) -> None:
    with pytest.raises(UnknownModelError, match=f"{HAIKU}, {SONNET}"):
        price_of(model)
    with pytest.raises(UnknownModelError):
        cost_usd(model, input_tokens=0, output_tokens=0)


def test_an_unknown_model_is_a_value_error_for_callers_that_catch_those() -> None:
    assert issubclass(UnknownModelError, ValueError)


@pytest.mark.parametrize("count", [-1, 1.5, True, "10", None])
def test_a_token_count_is_an_int_of_at_least_zero(count: object) -> None:
    with pytest.raises(ValueError, match="input_tokens"):
        cost_usd(HAIKU, input_tokens=count, output_tokens=0)
    with pytest.raises(ValueError, match="output_tokens"):
        cost_usd(HAIKU, input_tokens=0, output_tokens=count)
