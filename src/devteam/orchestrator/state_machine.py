"""States and transitions of a run.

States: planning, coding, test_writing, executing, feedback, dispute, ready_for_review,
exported, failed, budget_exhausted. The table with every transition is in
docs/proposal.md, section 6. "Interrupted" is not a state: an interrupted run is a run
whose event log has no final event.

This module is pure logic. `next_state` answers one question: a run is in this state and
this just happened, so where is it now? It makes no model call and reads no database. The
engine names what happened with a `Trigger`; a combination the table does not allow
raises `ForbiddenTransition`.

How we read the table where it leaves room:

- The token cap, and output that is still malformed after the repair call, can end a run
  in every state that makes a model call: planning, coding, test_writing, feedback and
  dispute. The sandbox step (executing) and ready_for_review make no model call.
- `single-oneshot` ends after its first revision, so its run goes from coding straight to
  ready_for_review. It writes no tests and has no loop, so a human can approve its result
  but cannot request changes.
- A benchmark run ends at ready_for_review: it is neither exported nor sent back to
  coding.
- The orchestrator owns the iteration limit. The engine counts the revisions and reports
  `ITERATION_LIMIT_REACHED`; the limit itself is a setting and is not known here. For the
  same reason the engine says whether a revision is the first of its run or a later one;
  the machine does not count revisions and cannot check that.

The event log and the read model keep state names as plain strings. `is_final` and
`next_state` accept them and turn them into the enums first, so no rule can be skipped by
passing a string. An unknown name raises ValueError.

At the start of every run the engine checks that no scoring module is loaded in the
process.

Requirements (docs/requirements.md): F6, F7, F8.
"""

from enum import StrEnum

from devteam.orchestrator.configs import VariantConfig


class State(StrEnum):
    """Where a run is. The values are the state names of the proposal."""

    PLANNING = "planning"
    CODING = "coding"
    TEST_WRITING = "test_writing"
    EXECUTING = "executing"
    FEEDBACK = "feedback"
    DISPUTE = "dispute"
    READY_FOR_REVIEW = "ready_for_review"
    EXPORTED = "exported"
    FAILED = "failed"
    BUDGET_EXHAUSTED = "budget_exhausted"


class Trigger(StrEnum):
    """What just happened in the current state. One per kind of arrow in the diagram."""

    PLAN_WRITTEN = "plan_written"
    FIRST_REVISION_WRITTEN = "first_revision_written"
    LATER_REVISION_WRITTEN = "later_revision_written"
    TEST_FLAGGED = "test_flagged"  # the code author flagged a test as wrong
    TESTS_WRITTEN = "tests_written"
    ALL_TESTS_PASSED = "all_tests_passed"
    # Anything else: a test failed or timed out, or the code did not load.
    TESTS_FAILED = "tests_failed"
    CHANGE_REQUESTED = "change_requested"  # the test author wrote the change request
    ITERATION_LIMIT_REACHED = "iteration_limit_reached"
    DISPUTE_SETTLED = "dispute_settled"  # the flagged test was kept or corrected
    HUMAN_APPROVED = "human_approved"  # the human approved and the bundle was written
    HUMAN_REQUESTED_CHANGES = "human_requested_changes"
    TOKEN_CAP_REACHED = "token_cap_reached"
    OUTPUT_MALFORMED = "output_malformed"  # still malformed after the repair call


class Mode(StrEnum):
    """Who waits at the end of a run: a human (product) or the scorer (benchmark)."""

    PRODUCT = "product"
    BENCHMARK = "benchmark"


class ForbiddenTransition(Exception):
    """The state table does not allow this trigger in this state for this run."""


# The states in which a model is called. Only here can the token cap or malformed output
# end a run.
MODEL_CALL_STATES = (
    State.PLANNING,
    State.CODING,
    State.TEST_WRITING,
    State.FEEDBACK,
    State.DISPUTE,
)

# A run in one of these states is over in every mode.
FINAL_STATES = frozenset({State.EXPORTED, State.FAILED, State.BUDGET_EXHAUSTED})

_ENDED_AT_A_MODEL_CALL = {
    (state, trigger): target
    for state in MODEL_CALL_STATES
    for trigger, target in (
        (Trigger.TOKEN_CAP_REACHED, State.BUDGET_EXHAUSTED),
        (Trigger.OUTPUT_MALFORMED, State.FAILED),
    )
}

# The four iterative variants: one line per arrow of the diagram in the proposal.
_LOOP_TRANSITIONS = {
    (State.PLANNING, Trigger.PLAN_WRITTEN): State.CODING,
    (State.CODING, Trigger.FIRST_REVISION_WRITTEN): State.TEST_WRITING,
    (State.CODING, Trigger.LATER_REVISION_WRITTEN): State.EXECUTING,
    (State.CODING, Trigger.TEST_FLAGGED): State.DISPUTE,
    (State.TEST_WRITING, Trigger.TESTS_WRITTEN): State.EXECUTING,
    (State.EXECUTING, Trigger.ALL_TESTS_PASSED): State.READY_FOR_REVIEW,
    (State.EXECUTING, Trigger.TESTS_FAILED): State.FEEDBACK,
    (State.FEEDBACK, Trigger.CHANGE_REQUESTED): State.CODING,
    (State.FEEDBACK, Trigger.ITERATION_LIMIT_REACHED): State.FAILED,
    (State.DISPUTE, Trigger.DISPUTE_SETTLED): State.EXECUTING,
    (State.READY_FOR_REVIEW, Trigger.HUMAN_APPROVED): State.EXPORTED,
    (State.READY_FOR_REVIEW, Trigger.HUMAN_REQUESTED_CHANGES): State.CODING,
    **_ENDED_AT_A_MODEL_CALL,
}

# `single-oneshot`: one call, no tests, no loop.
_ONESHOT_TRANSITIONS = {
    (State.CODING, Trigger.FIRST_REVISION_WRITTEN): State.READY_FOR_REVIEW,
    (State.CODING, Trigger.TOKEN_CAP_REACHED): State.BUDGET_EXHAUSTED,
    (State.CODING, Trigger.OUTPUT_MALFORMED): State.FAILED,
    (State.READY_FOR_REVIEW, Trigger.HUMAN_APPROVED): State.EXPORTED,
}


def initial_state(variant: VariantConfig) -> State:
    """Return the state in which a new run of `variant` starts."""
    return State.PLANNING if variant.plan_call else State.CODING


def is_final(state: State | str, mode: Mode | str) -> bool:
    """Say whether a run in `state` is over. A benchmark run is over at ready_for_review."""
    state, mode = State(state), Mode(mode)
    if mode is Mode.BENCHMARK and state is State.READY_FOR_REVIEW:
        return True
    return state in FINAL_STATES


def next_state(
    state: State | str, trigger: Trigger | str, *, variant: VariantConfig, mode: Mode | str
) -> State:
    """Return the state that follows `state` after `trigger`.

    Raises ForbiddenTransition if a run of `variant` in `mode` cannot take that step.
    """
    state, trigger, mode = State(state), Trigger(trigger), Mode(mode)
    refused = f"a {mode} run of {variant.name} in state {state} cannot take {trigger}"
    if is_final(state, mode):
        raise ForbiddenTransition(f"{refused}: the run is over")
    if state is State.PLANNING and not variant.plan_call:
        raise ForbiddenTransition(f"{refused}: the variant has no plan call")

    transitions = _LOOP_TRANSITIONS if variant.iterative else _ONESHOT_TRANSITIONS
    if (state, trigger) not in transitions:
        raise ForbiddenTransition(f"{refused}: the state table has no such transition")
    return transitions[(state, trigger)]
