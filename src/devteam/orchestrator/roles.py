"""What the engine expects of the roles it drives.

The engine builds no prompt and parses no model output: the agents in `devteam.agents` do
that (backlog B-16 for the single agent, B-22 for the team). The engine hands a role what
the role may see and a way to call the model, and gets a validated handoff back. The
protocol here is that seam, so the engine can be tested with a stand-in role and the
scripted LLM before any prompt template exists.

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
from typing import Protocol

from devteam.domain.models import CodeRevision, TaskView
from devteam.llm.client import LLMRequest, LLMResponse

# One model call of the run, already bound to the run's gateway and response limit.
ModelCall = Callable[[LLMRequest], LLMResponse]


class MalformedOutputError(Exception):
    """A role's output still failed validation after the repair call."""


class CodeAuthor(Protocol):
    """The role that writes the code: the single agent, or the coder of the team."""

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Write the first revision for `task`, calling the model only through `call_model`.

        The code must come from the response of the last call made through `call_model`:
        the engine links the revision to that call. Later revisions, which also see change
        requests, arrive with B-22.
        """
        ...
