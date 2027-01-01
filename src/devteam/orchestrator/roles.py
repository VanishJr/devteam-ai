"""What the engine expects of the roles it drives.

The engine builds no prompt and parses no model output: the agents in `devteam.agents` do
that (backlog B-16 for the single agent, B-22 for the team). The engine hands a role what
the role may see and a way to call the model, and gets a validated handoff back. The
protocols here are that seam, so the engine can be tested with a stand-in role and the
scripted LLM before any prompt template exists.

`CodeAuthor` is the seam of `single-oneshot`. `LoopRoles` is the seam of the loop of the
four iterative variants, which arrives with a later step of B-22: a planner, a tester and
the code author under its two names. What a role of the loop may see arrives as one of
the input types of `devteam.domain.views`, one per cell of the table "What each call can
see" (docs/protocol.md, section 3). The annotations below say which type each call takes:
the tester takes only the blind ones, which have no field for the code, and the code
author writes tests only with the code in view. The two test authors have no method name
in common, so a code author put in the tester's place by mistake fails at its first call.
Nothing checks annotations at run time, so a role has to refuse every input type but its
own itself.

A repair call directly follows the call it repairs and is made by the same role, so the
tokens of a repair call can be counted to that call from the step order alone.

How a role calls the model: only through the `ModelCall` it is given. The engine binds it
to the run's gateway and to the run's token cap as the response limit, so every call is
logged and counted against the budget. A role never learns how much budget is left.

How a role's work can end a run:

- Output that still fails validation after the one repair call: the role raises
  `MalformedOutputError`, and the run ends as failed.
- `BudgetExhaustedError` from a model call: the role lets it through, and the run ends as
  budget_exhausted.
- Any other error, such as a provider error: the role lets it through. The engine writes
  no event for it, so the run has no final event and counts as interrupted; the caller
  gets `RunInterruptedError` with the run id.

Requirements (docs/requirements.md): F7, F12.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from devteam.domain.models import ChangeRequest, CodeRevision, Plan, TaskView, TestSuite
from devteam.domain.views import (
    BlindChangeRequestView,
    BlindReviseView,
    BlindTestsView,
    CodeView,
    InViewChangeRequestView,
    InViewReviseView,
    InViewTestsView,
    PlanView,
)
from devteam.llm.client import LLMRequest, LLMResponse

# One model call of the run, already bound to the run's gateway and response limit.
ModelCall = Callable[[LLMRequest], LLMResponse]


class MalformedOutputError(Exception):
    """A role's output still failed validation after the repair call."""


class CodeAuthor(Protocol):
    """The role that writes the code of `single-oneshot`: the single agent."""

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Write the only revision for `task`, calling the model only through `call_model`.

        The handoff must come from the response of the last call made through
        `call_model`: the engine links what it stores to that call. This holds for every
        method of the roles below too.
        """
        ...


class PlanAuthor(Protocol):
    """The planner: writes the plan of a variant with a plan call."""

    def write_plan(self, view: PlanView, call_model: ModelCall) -> Plan:
        """Write the steps for the coder and the acceptance criteria for the test author."""
        ...


class LoopCodeAuthor(Protocol):
    """The code author of a loop variant: the coder of the team, or the single agent.

    It writes and revises the code in every loop variant. In the variants without a blind
    tester it is the test author too, with the code in view.
    """

    def write_first_revision(self, view: CodeView, call_model: ModelCall) -> CodeRevision:
        """Write revision 1 (the `code` call)."""
        ...

    def revise(
        self, view: BlindReviseView | InViewReviseView, call_model: ModelCall
    ) -> CodeRevision:
        """Write the next revision after a change request (the `revise` call)."""
        ...

    def write_tests_in_view(self, view: InViewTestsView, call_model: ModelCall) -> TestSuite:
        """Write the test suite of the run with the code in view (the `tests` call)."""
        ...

    def request_change_in_view(
        self, view: InViewChangeRequestView, call_model: ModelCall
    ) -> ChangeRequest:
        """Say what to change after a failed execution (the `change request` call)."""
        ...


class BlindTestAuthor(Protocol):
    """The tester: writes the tests and the change requests without sight of the code."""

    def write_tests(self, view: BlindTestsView, call_model: ModelCall) -> TestSuite:
        """Write the test suite of the run (the `tests` call)."""
        ...

    def request_change(self, view: BlindChangeRequestView, call_model: ModelCall) -> ChangeRequest:
        """Say what to change after a failed execution (the `change request` call)."""
        ...


@dataclass(frozen=True)
class LoopRoles:
    """The roles of the four iterative variants.

    `coder` and `single` are the same code author under two names: its calls are logged
    as `coder` in a team variant and as `single` in `single-iter`. The loop has to pick
    the roles of a run from the two switches of its variant and from nothing else.
    """

    planner: PlanAuthor
    coder: LoopCodeAuthor
    single: LoopCodeAuthor
    tester: BlindTestAuthor
