"""The budget rules and the ledger of a run (backlog B-14), without a gateway."""

import pytest
from pydantic import ValidationError

from devteam.llm.budget import (
    MIN_RESPONSE_TOKENS,
    BudgetExhaustedError,
    Ledger,
    LedgerEntry,
)
from devteam.llm.client import LLMResponse, TokenUsage


def usage(input_tokens: int, output_tokens: int, cached: int = 0) -> TokenUsage:
    return TokenUsage(
        input_tokens=input_tokens, output_tokens=output_tokens, cached_input_tokens=cached
    )


def response(stop: str) -> LLMResponse:
    return LLMResponse(text="def f(", usage=usage(10, 20), model_id="m", stop=stop)


# --- one cap on total tokens --------------------------------------------------------------


def test_the_cap_counts_input_plus_output_tokens_of_every_call() -> None:
    # Output tokens include the thinking tokens (TokenUsage), so thinking is counted too.
    ledger = Ledger(cap=30_000).plus("coder", "code", usage(1_000, 400))
    ledger = ledger.plus("tester", "tests", usage(1_200, 300))

    assert ledger.total == 2_900


def test_cached_input_tokens_are_part_of_the_input_and_not_added_on_top() -> None:
    ledger = Ledger(cap=30_000).plus("coder", "code", usage(1_000, 400, cached=600))

    assert ledger.total == 1_400


def test_the_protocol_floor_is_2000_tokens() -> None:
    assert MIN_RESPONSE_TOKENS == 2000


@pytest.mark.parametrize("cap", [0, -1, 30_000.0, "30000", True])
def test_a_cap_that_is_not_a_positive_int_is_rejected(cap) -> None:
    with pytest.raises(ValidationError):
        Ledger(cap=cap)


# --- usage per role and per kind of call -----------------------------------------------------


def test_usage_is_recorded_per_role_and_per_kind_of_call() -> None:
    ledger = (
        Ledger(cap=30_000)
        .plus("planner", "plan", usage(500, 100))
        .plus("coder", "code", usage(800, 300))
        .plus("coder", "repair", usage(900, 200))
        .plus("tester", "repair", usage(700, 50))
    )

    assert [(e.role, e.call_kind) for e in ledger.entries] == [
        ("planner", "plan"),
        ("coder", "code"),
        ("coder", "repair"),
        ("tester", "repair"),
    ]
    assert ledger.entries[2].usage == usage(900, 200)
    assert ledger.tokens_by_role() == {"planner": 600, "coder": 2_200, "tester": 750}
    assert ledger.tokens_by_call_kind() == {"plan": 600, "code": 1_100, "repair": 1_850}


def test_a_ledger_cannot_be_changed_and_plus_returns_a_new_one() -> None:
    empty = Ledger(cap=30_000)
    after = empty.plus("coder", "code", usage(10, 5))

    assert (empty.total, after.total) == (0, 15)
    with pytest.raises(ValidationError):
        after.cap = 1
    with pytest.raises(ValidationError):
        after.entries[0].role = "tester"
    assert isinstance(after.entries, tuple)  # no list that could be changed in place


def test_the_iteration_limit_is_not_part_of_the_ledger() -> None:
    assert set(Ledger.model_fields) == {"cap", "entries"}
    assert set(LedgerEntry.model_fields) == {"role", "call_kind", "usage"}


# --- the response limit ------------------------------------------------------------------


def test_under_the_cap_the_response_may_use_what_is_left_after_the_input() -> None:
    ledger = Ledger(cap=30_000).plus("coder", "code", usage(4_000, 1_000))

    assert ledger.response_limit(input_tokens=5_000, ceiling=30_000) == 20_000


def test_a_lower_limit_of_the_caller_is_kept() -> None:
    assert Ledger(cap=30_000).response_limit(input_tokens=5_000, ceiling=700) == 700


def test_exactly_2000_tokens_left_for_the_response_is_allowed() -> None:
    ledger = Ledger(cap=10_000).plus("coder", "code", usage(5_000, 1_000))

    assert ledger.response_limit(input_tokens=2_000, ceiling=10_000) == 2_000


@pytest.mark.parametrize("input_tokens", [2_001, 3_999, 4_000, 9_000])
def test_less_than_2000_tokens_left_for_the_response_is_refused(input_tokens: int) -> None:
    ledger = Ledger(cap=10_000).plus("coder", "code", usage(5_000, 1_000))

    with pytest.raises(BudgetExhaustedError, match="at least 2000 are needed"):
        ledger.response_limit(input_tokens=input_tokens, ceiling=10_000)


def test_a_run_above_its_cap_is_refused_and_not_given_a_negative_limit() -> None:
    # The count before a call is an estimate; the real usage may end a run above its cap.
    ledger = Ledger(cap=10_000).plus("coder", "code", usage(9_000, 1_050))

    with pytest.raises(BudgetExhaustedError, match="used 10050 of 10000"):
        ledger.response_limit(input_tokens=0, ceiling=10_000)


@pytest.mark.parametrize("count", [-1, 12.0, 12.5, True, "12", None])
def test_a_count_that_is_not_a_non_negative_int_is_rejected(count) -> None:
    with pytest.raises(ValueError, match="input token count"):
        Ledger(cap=30_000).response_limit(input_tokens=count, ceiling=30_000)


# --- a cut-off response ----------------------------------------------------------------


def test_a_response_cut_off_at_the_budgets_limit_ends_the_run() -> None:
    # Limit 2,500 = what was left after 6,000 used and 1,500 counted; it was all used.
    ledger = Ledger(cap=10_000).plus("coder", "code", usage(5_000, 1_000))
    ledger = ledger.plus("coder", "code", usage(1_500, 2_500))

    assert ledger.ends_the_run(response("max_tokens"))


def test_a_cut_off_response_ends_the_run_whenever_less_than_2000_is_left() -> None:
    # The caller's own limit and the budget's were the same; nothing is left for a call.
    ledger = Ledger(cap=10_000).plus("coder", "code", usage(1_000, 7_001))

    assert ledger.ends_the_run(response("max_tokens"))


def test_a_response_cut_off_at_the_callers_own_limit_with_budget_to_spare_does_not() -> None:
    ledger = Ledger(cap=10_000).plus("coder", "code", usage(1_000, 700))

    assert not ledger.ends_the_run(response("max_tokens"))


@pytest.mark.parametrize("stop", ["end", "refusal"])
def test_a_complete_response_or_a_refusal_never_ends_the_run_by_itself(stop: str) -> None:
    spent = Ledger(cap=10_000).plus("coder", "code", usage(1_000, 9_000))

    assert not spent.ends_the_run(response(stop))  # the next call is refused instead
