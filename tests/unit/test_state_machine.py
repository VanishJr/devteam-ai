"""The state table of proposal section 6 is an explicit state machine (backlog B-10).

The tables below are written out again by hand from docs/proposal.md, section 6, and do
not import the tables of the module under test. Every row is tested as an allowed
transition; every other combination of a state and a trigger is tested as forbidden.
"""

from itertools import product

import pytest

from devteam.orchestrator.configs import VARIANTS, VariantConfig, get_variant
from devteam.orchestrator.state_machine import (
    ForbiddenTransition,
    Mode,
    State,
    Trigger,
    initial_state,
    is_final,
    next_state,
)

TEAM = get_variant("team")
ONESHOT = get_variant("single-oneshot")
ITERATIVE = [variant for variant in VARIANTS.values() if variant.iterative]
EVERY_VARIANT = list(VARIANTS.values())
MODEL_CALL_STATES = ["planning", "coding", "test_writing", "feedback", "dispute"]

# (state, trigger, next state) for the full loop: the variant `team` in product mode.
LOOP_TABLE = [
    ("planning", "plan_written", "coding"),
    ("coding", "first_revision_written", "test_writing"),
    ("coding", "later_revision_written", "executing"),
    ("coding", "test_flagged", "dispute"),
    ("test_writing", "tests_written", "executing"),
    ("executing", "all_tests_passed", "ready_for_review"),
    ("executing", "tests_failed", "feedback"),
    ("feedback", "change_requested", "coding"),
    ("feedback", "iteration_limit_reached", "failed"),
    ("dispute", "dispute_settled", "executing"),
    ("ready_for_review", "human_approved", "exported"),
    ("ready_for_review", "human_requested_changes", "coding"),
    # The token cap can end a run at any model call, not only after feedback.
    ("planning", "token_cap_reached", "budget_exhausted"),
    ("coding", "token_cap_reached", "budget_exhausted"),
    ("test_writing", "token_cap_reached", "budget_exhausted"),
    ("feedback", "token_cap_reached", "budget_exhausted"),
    ("dispute", "token_cap_reached", "budget_exhausted"),
    # Output that is still malformed after the repair call.
    ("planning", "output_malformed", "failed"),
    ("coding", "output_malformed", "failed"),
    ("test_writing", "output_malformed", "failed"),
    ("feedback", "output_malformed", "failed"),
    ("dispute", "output_malformed", "failed"),
]

# `single-oneshot` in product mode: one call, no tests, no loop.
ONESHOT_TABLE = [
    ("coding", "first_revision_written", "ready_for_review"),
    ("coding", "token_cap_reached", "budget_exhausted"),
    ("coding", "output_malformed", "failed"),
    ("ready_for_review", "human_approved", "exported"),
]


def every_pair_not_in(table: list[tuple[str, str, str]]) -> list[tuple[str, str]]:
    """Every (state, trigger) combination that has no row in `table`."""
    allowed = {(state, trigger) for state, trigger, _ in table}
    return [
        (state.value, trigger.value)
        for state, trigger in product(State, Trigger)
        if (state.value, trigger.value) not in allowed
    ]


def transitions_of(variant: VariantConfig, mode: Mode) -> dict[tuple[State, Trigger], State]:
    """Ask the machine about every combination and keep the allowed ones."""
    allowed = {}
    for state, trigger in product(State, Trigger):
        try:
            allowed[(state, trigger)] = next_state(state, trigger, variant=variant, mode=mode)
        except ForbiddenTransition:
            pass
    return allowed


def walk(variant: VariantConfig, mode: Mode, triggers: list[Trigger]) -> list[State]:
    """Start a run and apply the triggers in order. Returns every state it passed."""
    states = [initial_state(variant)]
    for trigger in triggers:
        states.append(next_state(states[-1], trigger, variant=variant, mode=mode))
    return states


# --- the states ---


def test_the_states_are_the_ten_of_the_proposal_table() -> None:
    assert [state.value for state in State] == [
        "planning",
        "coding",
        "test_writing",
        "executing",
        "feedback",
        "dispute",
        "ready_for_review",
        "exported",
        "failed",
        "budget_exhausted",
    ]


def test_interrupted_is_not_a_state() -> None:
    with pytest.raises(ValueError):
        State("interrupted")


# --- every allowed transition, and the forbidden ones ---


@pytest.mark.parametrize(("state", "trigger", "expected"), LOOP_TABLE)
def test_the_loop_takes_every_transition_of_the_table(
    state: str, trigger: str, expected: str
) -> None:
    following = next_state(State(state), Trigger(trigger), variant=TEAM, mode=Mode.PRODUCT)

    assert following == State(expected)


@pytest.mark.parametrize(("state", "trigger"), every_pair_not_in(LOOP_TABLE))
def test_the_loop_forbids_every_transition_outside_the_table(state: str, trigger: str) -> None:
    with pytest.raises(ForbiddenTransition):
        next_state(State(state), Trigger(trigger), variant=TEAM, mode=Mode.PRODUCT)


def test_a_forbidden_transition_says_what_was_refused() -> None:
    with pytest.raises(ForbiddenTransition, match="team in state executing .* plan_written"):
        next_state(State.EXECUTING, Trigger.PLAN_WRITTEN, variant=TEAM, mode=Mode.PRODUCT)


def test_names_read_back_as_plain_strings_follow_the_same_rules() -> None:
    single_iter = get_variant("single-iter")

    assert next_state("coding", "first_revision_written", variant=TEAM, mode="product") == (
        State.TEST_WRITING
    )
    assert is_final("ready_for_review", "benchmark")
    with pytest.raises(ForbiddenTransition):
        next_state("ready_for_review", "human_approved", variant=TEAM, mode="benchmark")
    with pytest.raises(ForbiddenTransition):
        next_state("planning", "plan_written", variant=single_iter, mode="product")


def test_an_unknown_state_trigger_or_mode_is_an_error() -> None:
    with pytest.raises(ValueError):
        next_state("interrupted", "plan_written", variant=TEAM, mode="product")
    with pytest.raises(ValueError):
        next_state("coding", "revision_written", variant=TEAM, mode="product")
    with pytest.raises(ValueError):
        is_final("coding", "demo")


@pytest.mark.parametrize("trigger", ["token_cap_reached", "output_malformed"])
def test_a_run_can_end_at_every_model_call_and_only_there(trigger: str) -> None:
    ended = [
        state.value
        for state in State
        if (state, Trigger(trigger)) in transitions_of(TEAM, Mode.PRODUCT)
    ]

    assert ended == MODEL_CALL_STATES


@pytest.mark.parametrize("state", ["exported", "failed", "budget_exhausted"])
def test_a_final_state_is_final_and_has_no_way_out(state: str) -> None:
    for variant, mode in product(EVERY_VARIANT, Mode):
        assert is_final(State(state), mode)
        for trigger in Trigger:
            with pytest.raises(ForbiddenTransition):
                next_state(State(state), trigger, variant=variant, mode=mode)


@pytest.mark.parametrize(
    "state", ["planning", "coding", "test_writing", "executing", "feedback", "dispute"]
)
def test_a_working_state_is_never_final(state: str) -> None:
    for mode in Mode:
        assert not is_final(State(state), mode)


# --- product mode and benchmark mode ---


def test_a_product_run_waits_for_the_human_at_ready_for_review() -> None:
    assert not is_final(State.READY_FOR_REVIEW, Mode.PRODUCT)


@pytest.mark.parametrize("variant", EVERY_VARIANT, ids=lambda variant: variant.name)
def test_a_benchmark_run_ends_at_ready_for_review(variant: VariantConfig) -> None:
    assert is_final(State.READY_FOR_REVIEW, Mode.BENCHMARK)
    for trigger in Trigger:
        with pytest.raises(ForbiddenTransition):
            next_state(State.READY_FOR_REVIEW, trigger, variant=variant, mode=Mode.BENCHMARK)


@pytest.mark.parametrize("variant", EVERY_VARIANT, ids=lambda variant: variant.name)
def test_a_benchmark_run_can_never_take_human_requests_changes(variant: VariantConfig) -> None:
    for state in State:
        with pytest.raises(ForbiddenTransition):
            next_state(state, Trigger.HUMAN_REQUESTED_CHANGES, variant=variant, mode=Mode.BENCHMARK)


@pytest.mark.parametrize("variant", EVERY_VARIANT, ids=lambda variant: variant.name)
def test_the_modes_differ_only_at_ready_for_review(variant: VariantConfig) -> None:
    before_review = {
        pair: target
        for pair, target in transitions_of(variant, Mode.PRODUCT).items()
        if pair[0] is not State.READY_FOR_REVIEW
    }

    assert transitions_of(variant, Mode.BENCHMARK) == before_review


# --- variants ---


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("single-oneshot", "coding"),
        ("single-iter", "coding"),
        ("team-notester", "planning"),
        ("team-noplanner", "coding"),
        ("team", "planning"),
    ],
)
def test_a_run_starts_in_planning_only_with_a_plan_call(name: str, expected: str) -> None:
    assert initial_state(get_variant(name)) == State(expected)


@pytest.mark.parametrize("name", ["single-oneshot", "single-iter", "team-noplanner"])
def test_a_variant_without_a_plan_call_is_never_in_planning(name: str) -> None:
    for trigger, mode in product(Trigger, Mode):
        with pytest.raises(ForbiddenTransition):
            next_state(State.PLANNING, trigger, variant=get_variant(name), mode=mode)


@pytest.mark.parametrize("variant", EVERY_VARIANT, ids=lambda variant: variant.name)
def test_no_transition_leads_back_to_planning(variant: VariantConfig) -> None:
    for mode in Mode:
        assert State.PLANNING not in transitions_of(variant, mode).values()


def test_the_iterative_variants_share_every_transition_outside_planning() -> None:
    def outside_planning(variant: VariantConfig) -> dict[tuple[State, Trigger], State]:
        return {
            pair: target
            for pair, target in transitions_of(variant, Mode.PRODUCT).items()
            if pair[0] is not State.PLANNING
        }

    for variant in ITERATIVE:
        assert outside_planning(variant) == outside_planning(TEAM)


# --- single-oneshot ---


@pytest.mark.parametrize(("state", "trigger", "expected"), ONESHOT_TABLE)
def test_single_oneshot_takes_every_transition_of_its_table(
    state: str, trigger: str, expected: str
) -> None:
    following = next_state(State(state), Trigger(trigger), variant=ONESHOT, mode=Mode.PRODUCT)

    assert following == State(expected)


@pytest.mark.parametrize(("state", "trigger"), every_pair_not_in(ONESHOT_TABLE))
def test_single_oneshot_forbids_every_transition_outside_its_table(
    state: str, trigger: str
) -> None:
    with pytest.raises(ForbiddenTransition):
        next_state(State(state), Trigger(trigger), variant=ONESHOT, mode=Mode.PRODUCT)


def test_single_oneshot_ends_after_its_first_revision() -> None:
    states = walk(ONESHOT, Mode.BENCHMARK, [Trigger.FIRST_REVISION_WRITTEN])

    assert states == [State.CODING, State.READY_FOR_REVIEW]
    assert is_final(states[-1], Mode.BENCHMARK)


# --- whole runs ---


def test_a_run_whose_tests_pass_at_once_is_approved_and_exported() -> None:
    states = walk(
        TEAM,
        Mode.PRODUCT,
        [
            Trigger.PLAN_WRITTEN,
            Trigger.FIRST_REVISION_WRITTEN,
            Trigger.TESTS_WRITTEN,
            Trigger.ALL_TESTS_PASSED,
            Trigger.HUMAN_APPROVED,
        ],
    )

    assert states == [
        State.PLANNING,
        State.CODING,
        State.TEST_WRITING,
        State.EXECUTING,
        State.READY_FOR_REVIEW,
        State.EXPORTED,
    ]


def test_a_failing_revision_goes_through_feedback_to_the_next_revision() -> None:
    states = walk(
        get_variant("single-iter"),
        Mode.BENCHMARK,
        [
            Trigger.FIRST_REVISION_WRITTEN,
            Trigger.TESTS_WRITTEN,
            Trigger.TESTS_FAILED,
            Trigger.CHANGE_REQUESTED,
            Trigger.LATER_REVISION_WRITTEN,
            Trigger.ALL_TESTS_PASSED,
        ],
    )

    assert states == [
        State.CODING,
        State.TEST_WRITING,
        State.EXECUTING,
        State.FEEDBACK,
        State.CODING,
        State.EXECUTING,
        State.READY_FOR_REVIEW,
    ]
    assert is_final(states[-1], Mode.BENCHMARK)


def test_a_run_that_never_passes_fails_at_the_iteration_limit() -> None:
    states = walk(
        TEAM,
        Mode.PRODUCT,
        [
            Trigger.PLAN_WRITTEN,
            Trigger.FIRST_REVISION_WRITTEN,
            Trigger.TESTS_WRITTEN,
            Trigger.TESTS_FAILED,
            Trigger.CHANGE_REQUESTED,
            Trigger.LATER_REVISION_WRITTEN,
            Trigger.TESTS_FAILED,
            Trigger.ITERATION_LIMIT_REACHED,
        ],
    )

    assert states[-2:] == [State.FEEDBACK, State.FAILED]


def test_a_flagged_test_goes_through_dispute_back_to_executing() -> None:
    states = walk(
        get_variant("team-noplanner"),
        Mode.PRODUCT,
        [
            Trigger.FIRST_REVISION_WRITTEN,
            Trigger.TESTS_WRITTEN,
            Trigger.TESTS_FAILED,
            Trigger.CHANGE_REQUESTED,
            Trigger.TEST_FLAGGED,
            Trigger.DISPUTE_SETTLED,
        ],
    )

    assert states[-3:] == [State.CODING, State.DISPUTE, State.EXECUTING]


def test_a_human_change_request_leads_to_a_later_revision_not_to_new_tests() -> None:
    states = walk(
        TEAM,
        Mode.PRODUCT,
        [
            Trigger.PLAN_WRITTEN,
            Trigger.FIRST_REVISION_WRITTEN,
            Trigger.TESTS_WRITTEN,
            Trigger.ALL_TESTS_PASSED,
            Trigger.HUMAN_REQUESTED_CHANGES,
            Trigger.LATER_REVISION_WRITTEN,
        ],
    )

    assert states[-3:] == [State.READY_FOR_REVIEW, State.CODING, State.EXECUTING]
