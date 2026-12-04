"""Read model for the dashboard: read-only views built from the event log.

The dashboard never talks to the database directly. It calls `list_runs` and `get_run`
and gets immutable objects back. The types are fixed in docs/implementation-plan.md,
section 4.5; the two functions arrive with backlog item B-11.

Requirements (docs/requirements.md): F9, F14.
"""

from typing import Any

from pydantic import AwareDatetime, Field

from devteam.domain.models import ExecutionReport, FrozenModel


class RunSummary(FrozenModel):
    """One line of the run list."""

    run_id: str = Field(min_length=1)
    task_title: str
    variant: str
    state: str  # a state name from proposal section 6, or "interrupted"
    tokens_used: int = Field(ge=0)
    started_at: AwareDatetime  # a datetime with a time zone; the read model uses UTC


class RunDetail(RunSummary):
    """Everything the run page shows."""

    events: list[dict[str, Any]]  # event type, time and payload, in order
    revisions: list[str]  # code of each revision, oldest first
    last_execution: ExecutionReport | None
    provenance: dict[str, Any]  # model id, prompt version, tokens per role


def list_runs() -> list[RunSummary]:
    """Return a summary of every run."""
    raise NotImplementedError("list_runs arrives with backlog item B-11")


def get_run(run_id: str) -> RunDetail:
    """Return the detail of one run. Raises KeyError if there is no such run."""
    raise NotImplementedError("get_run arrives with backlog item B-11")
