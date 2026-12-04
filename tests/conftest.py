"""Fixtures shared by all tests.

Holds the fake read model. It lives here, not in a helper module, because pytest runs
with `--import-mode=importlib`, which does not let tests import other files in `tests/`.
Fixtures in this file are available to every test without an import.
"""

from datetime import UTC, datetime

import pytest

from devteam.domain.models import TaskSpec
from devteam.storage.queries import RunDetail, RunSummary

# Fixed start time, so that pages rendered from the fake look the same on every run.
FAKE_STARTED_AT = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
TITLE_CHARS = 80


class FakeReadModel:
    """In-memory stand-in for `orchestrator.engine` and `storage.queries`.

    It has the same three functions as the two real modules (`start_run`, `list_runs`,
    `get_run`) and keeps runs in a dict. Nothing is planned, coded or executed: a started
    run stays in its first state. A test that needs a finished run builds a `RunDetail`
    and hands it to `add_run`.
    """

    def __init__(self) -> None:
        """Start with no runs."""
        self._runs: dict[str, RunDetail] = {}
        self._started = 0

    def add_run(self, detail: RunDetail) -> None:
        """Store a prepared run, for example one that is ready for review."""
        if detail.run_id in self._runs:
            raise ValueError(f"the fake read model already has a run {detail.run_id!r}")
        self._runs[detail.run_id] = detail

    def start_run(self, spec: TaskSpec, variant: str = "single-oneshot") -> str:
        """Record a new run in the state `coding` and return its run id.

        The title is the first line of the specification. That rule belongs to the fake;
        the real one is decided with B-10 and B-11.
        """
        self._started += 1
        run_id = f"fake-run-{self._started}"
        self.add_run(
            RunDetail(
                run_id=run_id,
                task_title=spec.specification.splitlines()[0][:TITLE_CHARS],
                variant=variant,
                state="coding",
                tokens_used=0,
                started_at=FAKE_STARTED_AT,
                events=[],
                revisions=[],
                last_execution=None,
                provenance={},
            )
        )
        return run_id

    def list_runs(self) -> list[RunSummary]:
        """Return a summary of every stored run, oldest first."""
        summary_fields = set(RunSummary.model_fields)
        return [
            RunSummary(**detail.model_dump(include=summary_fields))
            for detail in self._runs.values()
        ]

    def get_run(self, run_id: str) -> RunDetail:
        """Return one stored run. Raises KeyError if there is no such run."""
        return self._runs[run_id]


@pytest.fixture
def fake_read_model() -> FakeReadModel:
    """Give the test an empty fake read model."""
    return FakeReadModel()
