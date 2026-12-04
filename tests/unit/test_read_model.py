"""The engine and read-model contract, and the fake read model that tests build on."""

import inspect
from datetime import UTC, datetime
from typing import get_type_hints

import pytest
from pydantic import ValidationError

from devteam.domain.models import ExecutionReport, TaskSpec
from devteam.orchestrator import engine
from devteam.storage import queries
from devteam.storage.queries import RunDetail, RunSummary

STARTED_AT = datetime(2026, 12, 4, 9, 30, tzinfo=UTC)


def summary_fields(**changes: object) -> dict[str, object]:
    fields = {
        "run_id": "run-7",
        "task_title": "Sum of two numbers",
        "variant": "single-oneshot",
        "state": "ready_for_review",
        "tokens_used": 1200,
        "started_at": STARTED_AT,
    }
    return fields | changes


def finished_run() -> RunDetail:
    return RunDetail(
        **summary_fields(),
        events=[{"type": "revision_created", "time": "2026-12-04T09:30:05Z", "payload": {}}],
        revisions=["def add(a, b):\n    return a + b\n"],
        last_execution=ExecutionReport(
            load_error=None, results=[], end_reason="completed", duration_s=0.1, image="fake"
        ),
        provenance={"model_id": "model-x", "prompt_version": "v1", "tokens": {"single": 1200}},
    )


# --- contract ---


def test_run_summary_accepts_valid_input() -> None:
    assert RunSummary(**summary_fields()).state == "ready_for_review"


@pytest.mark.parametrize("changes", [{"tokens_used": -1}, {"run_id": ""}, {"score": 1.0}])
def test_run_summary_rejects_bad_input(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RunSummary(**summary_fields(**changes))


def test_run_summary_rejects_a_start_time_without_a_time_zone() -> None:
    with pytest.raises(ValidationError):
        RunSummary(**summary_fields(started_at=datetime(2026, 12, 4, 9, 30)))


def test_run_detail_extends_the_summary() -> None:
    added = set(RunDetail.model_fields) - set(RunSummary.model_fields)

    assert issubclass(RunDetail, RunSummary)
    assert added == {"events", "revisions", "last_execution", "provenance"}


def test_engine_and_queries_match_the_contract() -> None:
    assert get_type_hints(engine.start_run) == {"spec": TaskSpec, "variant": str, "return": str}
    assert inspect.signature(engine.start_run).parameters["variant"].default == "single-oneshot"
    assert get_type_hints(queries.list_runs) == {"return": list[RunSummary]}
    assert get_type_hints(queries.get_run) == {"run_id": str, "return": RunDetail}


def test_real_engine_and_queries_are_not_implemented_yet() -> None:
    with pytest.raises(NotImplementedError, match="B-10"):
        engine.start_run(TaskSpec(specification="Add two numbers."))
    with pytest.raises(NotImplementedError, match="B-11"):
        queries.list_runs()
    with pytest.raises(NotImplementedError, match="B-11"):
        queries.get_run("run-1")


# --- fake read model (fixture in tests/conftest.py) ---


def test_fake_read_model_has_the_signatures_of_the_real_modules(fake_read_model) -> None:
    pairs = [
        (fake_read_model.start_run, engine.start_run),
        (fake_read_model.list_runs, queries.list_runs),
        (fake_read_model.get_run, queries.get_run),
    ]

    for fake, real in pairs:
        assert inspect.signature(fake) == inspect.signature(real)


def test_fake_read_model_lists_a_started_run(fake_read_model) -> None:
    spec = TaskSpec(specification="Return the sum of two numbers.\nBoth are integers.")

    run_id = fake_read_model.start_run(spec)

    assert fake_read_model.list_runs() == [
        RunSummary(
            run_id=run_id,
            task_title="Return the sum of two numbers.",
            variant="single-oneshot",
            state="coding",
            tokens_used=0,
            started_at=fake_read_model.get_run(run_id).started_at,
        )
    ]
    assert fake_read_model.get_run(run_id).revisions == []


def test_fake_read_model_gives_each_run_its_own_id(fake_read_model) -> None:
    spec = TaskSpec(specification="Add two numbers.")

    first = fake_read_model.start_run(spec)
    second = fake_read_model.start_run(spec, variant="team")

    assert first != second
    assert [run.variant for run in fake_read_model.list_runs()] == ["single-oneshot", "team"]


def test_fake_read_model_returns_a_prepared_run(fake_read_model) -> None:
    detail = finished_run()

    fake_read_model.add_run(detail)

    assert fake_read_model.get_run("run-7") is detail
    assert fake_read_model.list_runs()[0].tokens_used == 1200


def test_fake_read_model_never_replaces_a_stored_run(fake_read_model) -> None:
    fake_read_model.add_run(finished_run())
    fake_read_model.start_run(TaskSpec(specification="Add two numbers."))

    assert len(fake_read_model.list_runs()) == 2
    with pytest.raises(ValueError, match="already has a run"):
        fake_read_model.add_run(finished_run())


def test_fake_read_model_raises_key_error_for_an_unknown_run(fake_read_model) -> None:
    with pytest.raises(KeyError):
        fake_read_model.get_run("no-such-run")
