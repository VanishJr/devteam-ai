"""Tests of the real read model (#55): `list_runs` and `get_run` of `devteam.storage.queries`.

Runs come from the real engine with the scripted LLM and the fake sandbox, or are written
event by event when a test needs a log the engine does not write yet: a human decision, a
second revision, a failed attempt that was billed. No network, no Docker, and no code is
run.

The tests in the first section run against the fake read model of tests/conftest.py and
against the real one, so the dashboard behaves the same after it switches (B-20).
"""

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from devteam.domain.events import (
    EVENT_TYPES,
    ChangesRequestedByHuman,
    EventIds,
    ExecutionFinished,
    LoadChecked,
    RevisionCreated,
    RunApproved,
    RunEvent,
    RunExported,
    RunReadyForReview,
    TaskSubmitted,
)
from devteam.domain.models import (
    AcceptanceDecision,
    CodeRevision,
    ExecutionReport,
    FunctionSignature,
    PublicTask,
    TaskSpec,
    TaskView,
)
from devteam.llm.call_log import CallLog, RunKey
from devteam.llm.client import LLMRequest, LLMResponse, RequestPart, TokenUsage
from devteam.llm.fake import ScriptedLLM, Session, SessionStep
from devteam.orchestrator import engine as engine_module
from devteam.orchestrator.engine import Engine, RunInterruptedError, install_engine
from devteam.orchestrator.roles import MalformedOutputError, ModelCall
from devteam.orchestrator.state_machine import State
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.fake import FakeSandbox
from devteam.storage import queries
from devteam.storage.artifacts import ArtifactStore
from devteam.storage.db import SCHEMA_VERSION, SchemaVersionError, connect, migrate, schema_version
from devteam.storage.event_log import EventLog
from devteam.storage.queries import (
    INTERRUPTED,
    STATE_AFTER_EVENT,
    DatabaseNotInstalledError,
    RunDetail,
    RunSummary,
    get_run,
    install_database,
    list_runs,
)

CODE = "def add(a, b):\n    return a + b\n"
SPEC = TaskSpec(
    specification="Write add(a, b) that returns the sum of two numbers.\nBoth are integers.",
    signature=FunctionSignature(name="add", parameters=["a", "b"]),
    held_back_checks=["assert add(-1, 1) == 0"],
)
PUBLIC_TASK = PublicTask(
    task_id=17,
    text="Write a function that adds two numbers.\nBoth are integers.",
    signature=FunctionSignature(name="add", parameters=["a", "b"]),
)
PARAMETERS = {"provider": "scripted", "model": "scripted-llm", "effort": "medium"}
TOKEN_CAP = 30_000
LIMITS = SandboxLimits(timeout_s=5)


def report(load_error: str | None = None) -> ExecutionReport:
    """An execution report with no test results."""
    return ExecutionReport(
        load_error=load_error, results=[], end_reason="completed", duration_s=0.1, image="fake"
    )


def code_step(
    text: str = CodeRevision(code=CODE).model_dump_json(),
    input_tokens: int = 300,
    output_tokens: int = 100,
) -> SessionStep:
    """A scripted answer to the code author's call."""
    usage = TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens)
    return SessionStep(role="single", call_kind="code", text=text, usage=usage)


class StubAuthor:
    """Stand-in for the single agent of B-16, as in test_engine.py: one call, no repair."""

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Ask the model once with the task text and parse its answer."""
        request = LLMRequest(
            role="single",
            call_kind="code",
            prompt_version="test-stub",
            parts=[RequestPart(origin="task_field", text=task.text)],
            output_schema=CodeRevision.model_json_schema(),
        )
        try:
            return CodeRevision.model_validate_json(call_model(request).text)
        except ValueError as error:
            raise MalformedOutputError(str(error)) from error


def make_engine(
    database: Path,
    steps: list[SessionStep],
    reports: list[ExecutionReport] | None = None,
    token_cap: int = TOKEN_CAP,
) -> Engine:
    """An engine on `database` with a scripted session and sandbox reports."""
    return Engine(
        database=database,
        client=ScriptedLLM(Session(steps=steps)),
        call_parameters=PARAMETERS,
        token_cap=token_cap,
        sandbox=FakeSandbox([report()] * len(steps) if reports is None else reports),
        sandbox_limits=LIMITS,
        code_author=StubAuthor(),
    )


# Tests here start runs: no scoring module loaded and no engine installed (tests/conftest.py).
pytestmark = pytest.mark.usefixtures("run_process")


@pytest.fixture(autouse=True)
def no_database_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with no database installed for the read model."""
    monkeypatch.setattr(queries, "_database", None)


@pytest.fixture
def database(tmp_path: Path) -> Path:
    """Install a database file for the read model. The file does not exist yet."""
    path = tmp_path / "devteam.db"
    install_database(path)
    return path


@pytest.fixture
def log(database: Path) -> Iterator[sqlite3.Connection]:
    """A migrated connection to the installed database, for writing a log by hand."""
    with closing(connect(database)) as conn:
        migrate(conn)
        yield conn


def put(conn: sqlite3.Connection, content: str) -> str:
    """Store an artifact and return its hash."""
    return ArtifactStore(conn).put(content)


def write(conn: sqlite3.Connection, event: RunEvent) -> None:
    """Append one event to the log."""
    EventLog(conn).append(**event.log_arguments())


def submit(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    variant: str = "single-oneshot",
    task: TaskSpec | PublicTask = SPEC,
) -> EventIds:
    """Start a run by hand: store the task and write task_submitted.

    A `TaskSpec` starts a product run and a `PublicTask` a benchmark run, as in the engine.
    """
    ids = EventIds(
        project_id="default", task_id=f"task-of-{run_id}", attempt_id=f"try-{run_id}", run_id=run_id
    )
    task_hash = put(conn, task.model_dump_json())
    mode = "product" if isinstance(task, TaskSpec) else "benchmark"
    write(conn, TaskSubmitted(ids=ids, task_hash=task_hash, variant=variant, mode=mode))
    return ids


def add_revision(
    conn: sqlite3.Connection, ids: EventIds, number: int, code: str, call: str
) -> None:
    """Store the code of a revision and write revision_created."""
    code_hash = put(conn, code)
    revision = RevisionCreated(
        ids=ids, revision=number, code_hash=code_hash, llm_call_id=call, tokens_used=0
    )
    write(conn, revision)


def call_log(conn: sqlite3.Connection, ids: EventIds, variant: str = "single-oneshot") -> CallLog:
    """The call log of a hand-written run, under the key the engine uses outside a sweep."""
    key = RunKey(sweep_id=ids.run_id, task_id=ids.task_id, variant=variant, repetition=1)
    return CallLog(conn, key, PARAMETERS)


def llm_request(role: str = "single", kind: str = "code", version: str = "v1") -> LLMRequest:
    """A request as an agent would send it."""
    part = RequestPart(origin="template", text="Write the code.")
    return LLMRequest(
        role=role, call_kind=kind, prompt_version=version, parts=[part], output_schema=None
    )


def response(input_tokens: int, output_tokens: int) -> LLMResponse:
    """A response of the model "model-x"."""
    usage = TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens)
    return LLMResponse(text="{}", usage=usage, model_id="model-x", stop="end")


# --- same tests as the fake read model (criterion: the real one passes them too) ---


@pytest.fixture(params=["fake", "real"])
def read_model(request: pytest.FixtureRequest, fake_read_model, database: Path) -> object:
    """The fake read model, or the real engine and read model on a new database."""
    if request.param == "fake":
        return fake_read_model
    install_engine(make_engine(database, [code_step()] * 3))
    return SimpleNamespace(start_run=engine_module.start_run, list_runs=list_runs, get_run=get_run)


def test_a_new_read_model_lists_no_runs(read_model) -> None:
    assert read_model.list_runs() == []


def test_a_started_run_is_listed_once_with_its_title_variant_and_start_time(read_model) -> None:
    run_id = read_model.start_run(TaskSpec(specification="Return the sum.\nBoth are integers."))

    [summary] = read_model.list_runs()

    assert (summary.run_id, summary.task_title) == (run_id, "Return the sum.")
    assert summary.variant == "single-oneshot"
    assert summary.state in {state.value for state in State} | {INTERRUPTED}
    assert summary.started_at.utcoffset() == timedelta(0)


def test_the_summary_of_a_run_is_the_same_in_the_list_and_in_the_detail(read_model) -> None:
    run_id = read_model.start_run(SPEC)

    detail = read_model.get_run(run_id)

    assert isinstance(detail, RunDetail)
    summary_fields = set(RunSummary.model_fields)
    assert read_model.list_runs() == [RunSummary(**detail.model_dump(include=summary_fields))]


def test_each_run_gets_its_own_id_and_runs_are_listed_oldest_first(read_model) -> None:
    first = read_model.start_run(TaskSpec(specification="Add two numbers."))
    second = read_model.start_run(TaskSpec(specification="Multiply two numbers."))

    assert first != second
    assert [(run.run_id, run.task_title) for run in read_model.list_runs()] == [
        (first, "Add two numbers."),
        (second, "Multiply two numbers."),
    ]


def test_the_title_is_the_first_line_cut_to_80_characters(read_model) -> None:
    read_model.start_run(TaskSpec(specification="x" * 100 + "\nThe second line."))

    assert read_model.list_runs()[0].task_title == "x" * 80


def test_an_unknown_run_id_raises_key_error(read_model) -> None:
    read_model.start_run(SPEC)

    for run_id in ("no-such-run", ""):
        with pytest.raises(KeyError):
            read_model.get_run(run_id)


# --- list_runs: one summary per run, from the event log ---


def test_list_runs_gives_each_run_the_state_of_its_own_events(database: Path) -> None:
    engine = make_engine(database, [code_step(), code_step(text="no revision")], [report()])
    done = engine.start_run(SPEC)
    failed = engine.start_run(SPEC)

    assert [(run.run_id, run.state) for run in list_runs()] == [
        (done, "ready_for_review"),
        (failed, "failed"),
    ]


def test_a_run_is_listed_from_its_events_alone(log: sqlite3.Connection) -> None:
    submit(log, "run-1")
    EventLog(log).append("sweep_note", {"text": "an event of no run"})  # not a run

    [summary] = list_runs()

    assert summary == RunSummary(
        run_id="run-1",
        task_title="Write add(a, b) that returns the sum of two numbers.",
        variant="single-oneshot",
        state=INTERRUPTED,
        tokens_used=0,  # the call log has no row of this run
        started_at=summary.started_at,
    )


# --- tokens: from the call log, counted like the ledger (deviation from "event log only") ---


def test_tokens_used_is_the_ledger_total_also_for_a_run_without_a_revision(
    database: Path,
) -> None:
    steps = [code_step(input_tokens=420, output_tokens=95), code_step(text="no revision")]
    engine = make_engine(database, steps, [report()])
    done = engine.start_run(SPEC)
    failed = engine.start_run(SPEC)

    assert {run.run_id: run.tokens_used for run in list_runs()} == {done: 515, failed: 400}
    revision_event = get_run(done).events[1]
    assert revision_event["payload"]["tokens_used"] == 515  # what the event log says


def test_tokens_count_every_billed_attempt_of_the_run_and_nothing_else(
    log: sqlite3.Connection,
) -> None:
    ids = submit(log, "run-1")
    calls = call_log(log, ids)
    calls.record_response(1, llm_request(), 2000, response(300, 100))
    calls.record_failure(2, llm_request(), 2000, TimeoutError("no answer"), transient=True)
    billed = TokenUsage(input_tokens=50, output_tokens=10)
    calls.record_failure(
        2, llm_request(), 2000, ValueError("unusable"), transient=False, usage=billed
    )
    other = submit(log, "run-2")
    call_log(log, other).record_response(1, llm_request(), 2000, response(900, 100))

    ledger = sum(
        usage.input_tokens + usage.output_tokens
        for step in (1, 2)
        for _, _, usage in calls.billed_usage(step)
    )
    assert ledger == 460
    assert [run.tokens_used for run in list_runs()] == [460, 1000]
    assert get_run("run-1").tokens_used == 460


# --- runs inside a sweep: the call log key is the sweep, task, variant, repetition, start ---

IN_SWEEP = {"sweep_id": "sweep-1", "variant": "single-oneshot"}


def test_each_repetition_of_a_sweep_counts_the_tokens_under_its_own_key(database: Path) -> None:
    steps = [code_step(input_tokens=420, output_tokens=95), code_step()]
    engine = make_engine(database, steps)
    first = engine.run_in_sweep(PUBLIC_TASK, **IN_SWEEP, repetition=1)
    second = engine.run_in_sweep(PUBLIC_TASK, **IN_SWEEP, repetition=2)

    assert [(run.run_id, run.state, run.tokens_used) for run in list_runs()] == [
        (first, "ready_for_review", 515),
        (second, "ready_for_review", 400),
    ]
    detail = get_run(second)
    assert detail.task_title == "Write a function that adds two numbers."
    assert detail.provenance == {
        "model_id": "scripted-llm",
        "prompt_version": "test-stub",
        "tokens": {"single": 400},
    }


@pytest.mark.parametrize(
    ("first_steps", "restart_steps"),
    [
        # The provider fails before it answers; the restart pays for the call.
        ([SessionStep(role="single", call_kind="code", error="fatal")], [code_step()]),
        # The sandbox fails after the answer is stored; the restart takes it from the log.
        ([code_step()], []),
    ],
)
def test_an_interrupted_run_and_its_restart_in_a_sweep_share_one_key_and_one_token_sum(
    database: Path, first_steps: list[SessionStep], restart_steps: list[SessionStep]
) -> None:
    with pytest.raises(RunInterruptedError) as raised:
        make_engine(database, first_steps, reports=[]).run_in_sweep(
            PUBLIC_TASK, **IN_SWEEP, repetition=1
        )
    restarted = make_engine(database, restart_steps, reports=[report()])
    restart = restarted.run_in_sweep(PUBLIC_TASK, **IN_SWEEP, repetition=1)

    interrupted = raised.value.run_id
    assert [(run.run_id, run.state, run.tokens_used) for run in list_runs()] == [
        (interrupted, INTERRUPTED, 400),
        (restart, "ready_for_review", 400),
    ]
    assert get_run(interrupted).provenance["tokens"] == get_run(restart).provenance["tokens"]


def test_a_voided_run_and_its_new_start_each_show_their_own_tokens(database: Path) -> None:
    voided_steps = [code_step(input_tokens=420, output_tokens=95)]
    with pytest.raises(RunInterruptedError) as raised:  # the sandbox fails after the answer
        make_engine(database, voided_steps, reports=[]).run_in_sweep(
            PUBLIC_TASK, **IN_SWEEP, repetition=1
        )
    again = make_engine(database, [code_step()]).run_in_sweep(
        PUBLIC_TASK, **IN_SWEEP, repetition=1, start=2
    )

    assert [(run.run_id, run.state, run.tokens_used) for run in list_runs()] == [
        (raised.value.run_id, INTERRUPTED, 515),
        (again, "ready_for_review", 400),
    ]
    assert get_run(again).provenance["tokens"] == {"single": 400}


# --- get_run: events, revisions, last execution, provenance ---


def test_get_run_returns_the_events_the_revision_the_load_report_and_the_provenance(
    database: Path,
) -> None:
    loaded_badly = report(load_error="SyntaxError: invalid syntax")
    engine = make_engine(database, [code_step(input_tokens=420, output_tokens=95)], [loaded_badly])
    run_id = engine.start_run(SPEC)

    detail = get_run(run_id)

    with closing(connect(database)) as conn:
        stored = EventLog(conn).read_run(run_id)
    assert detail.events == [
        {"type": event.event_type, "time": event.created_at, "payload": event.payload}
        for event in stored
    ]
    assert [event["type"] for event in detail.events] == [
        "task_submitted",
        "revision_created",
        "load_checked",
        "run_ready_for_review",
    ]
    assert detail.revisions == [CODE]
    assert detail.last_execution == loaded_badly
    assert detail.provenance == {
        "model_id": "scripted-llm",
        "prompt_version": "test-stub",
        "tokens": {"single": 515},
    }


def test_a_run_without_a_revision_has_no_code_no_execution_and_no_model(database: Path) -> None:
    run_id = make_engine(database, [code_step(text="no revision")], []).start_run(SPEC)

    detail = get_run(run_id)

    assert (detail.revisions, detail.last_execution) == ([], None)
    assert detail.provenance == {
        "model_id": None,
        "prompt_version": None,
        "tokens": {"single": 400},
    }


def test_revisions_are_oldest_first_and_execution_and_provenance_are_of_the_latest(
    log: sqlite3.Connection,
) -> None:
    ids = submit(log, "run-1", variant="team")
    calls = call_log(log, ids, variant="team")
    calls.record_response(1, llm_request("planner", "plan", "plan-v1"), 2000, response(100, 50))
    first = calls.record_response(
        2, llm_request("coder", "code", "code-v1"), 2000, response(300, 100)
    )
    add_revision(log, ids, 1, "v1", first)
    failed_load = put(log, report(load_error="NameError").model_dump_json())
    write(log, LoadChecked(ids=ids, revision=1, report_hash=failed_load, loaded=False))
    second = calls.record_response(
        3, llm_request("coder", "code", "code-v2"), 2000, response(400, 100)
    )
    add_revision(log, ids, 2, "v2", second)
    passed = report()
    passed_hash, suite_hash = put(log, passed.model_dump_json()), put(log, "the suite")
    write(
        log,
        ExecutionFinished(
            ids=ids, revision=2, tests_hash=suite_hash, report_hash=passed_hash, all_passed=True
        ),
    )

    detail = get_run("run-1")

    assert detail.revisions == ["v1", "v2"]
    assert detail.last_execution == passed
    assert detail.provenance == {
        "model_id": "model-x",
        "prompt_version": "code-v2",
        "tokens": {"planner": 150, "coder": 900},
    }
    assert list(detail.provenance["tokens"]) == ["planner", "coder"]  # in order of first use


def test_the_last_execution_can_belong_to_the_revision_before_the_last(
    log: sqlite3.Connection,
) -> None:
    ids = submit(log, "run-1")
    calls = call_log(log, ids)
    add_revision(log, ids, 1, "v1", calls.record_response(1, llm_request(), 2000, response(9, 1)))
    first_load = report(load_error="NameError")
    first_hash = put(log, first_load.model_dump_json())
    write(log, LoadChecked(ids=ids, revision=1, report_hash=first_hash, loaded=False))
    # The run stops after saving revision 2 and before loading it.
    add_revision(log, ids, 2, "v2", calls.record_response(2, llm_request(), 2000, response(9, 1)))

    detail = get_run("run-1")

    assert (detail.revisions, detail.state) == (["v1", "v2"], INTERRUPTED)
    assert detail.last_execution == first_load


def test_a_missing_artifact_is_reported_and_not_taken_for_an_unknown_run(
    log: sqlite3.Connection,
) -> None:
    ids = submit(log, "run-1")
    call = call_log(log, ids).record_response(1, llm_request(), 2000, response(300, 100))
    no_artifact = "0" * 64
    revision = RevisionCreated(
        ids=ids, revision=1, code_hash=no_artifact, llm_call_id=call, tokens_used=400
    )
    write(log, revision)

    with pytest.raises(RuntimeError, match="missing from the store"):
        get_run("run-1")


def test_a_revision_whose_llm_call_is_not_in_the_call_log_is_reported(
    log: sqlite3.Connection,
) -> None:
    ids = submit(log, "run-1")
    add_revision(log, ids, 1, "v1", call="lost")

    with pytest.raises(RuntimeError, match="not in the call log"):
        get_run("run-1")


# --- state: the state after the run's last event ---

# Every event type and the state a run is in when that event is the last one in its log.
EXPECTED_STATE_AFTER = {
    "task_submitted": "interrupted",
    "attempt_started": "interrupted",
    "plan_created": "interrupted",
    "revision_created": "interrupted",
    "tests_created": "interrupted",
    "execution_finished": "interrupted",
    "load_checked": "interrupted",
    "change_requested": "interrupted",
    "test_disputed": "interrupted",
    "dispute_settled": "interrupted",
    "run_ready_for_review": "ready_for_review",
    "run_failed": "failed",
    "run_budget_exhausted": "budget_exhausted",
    "changes_requested_by_human": "interrupted",
    "run_approved": "ready_for_review",  # exported only once the bundle is written
    "run_exported": "exported",
    "run_resumed": "interrupted",
}


def test_every_event_type_has_a_state_after_it() -> None:
    assert set(EXPECTED_STATE_AFTER) == set(EVENT_TYPES)  # a new event type needs a decision
    assert STATE_AFTER_EVENT == EXPECTED_STATE_AFTER
    assert set(STATE_AFTER_EVENT.values()) <= {state.value for state in State} | {INTERRUPTED}


@pytest.mark.parametrize(
    ("steps", "reports", "token_cap", "state"),
    [
        ([code_step()], [report()], TOKEN_CAP, "ready_for_review"),
        ([code_step(text="no revision")], [], TOKEN_CAP, "failed"),
        ([code_step()], [], 2000, "budget_exhausted"),  # 2,000 leaves no room for a response
    ],
)
def test_the_state_of_an_engine_run_is_the_state_after_its_last_event(
    database: Path,
    steps: list[SessionStep],
    reports: list[ExecutionReport],
    token_cap: int,
    state: str,
) -> None:
    run_id = make_engine(database, steps, reports, token_cap).start_run(SPEC)

    assert [run.state for run in list_runs()] == [state]
    assert get_run(run_id).state == state


@pytest.mark.parametrize(
    ("steps", "reports"),
    [
        ([SessionStep(role="single", call_kind="code", error="fatal")], []),  # provider fails
        ([code_step()], []),  # the sandbox fails after the revision is saved
    ],
)
def test_a_run_whose_log_has_no_final_event_is_interrupted(
    database: Path, steps: list[SessionStep], reports: list[ExecutionReport]
) -> None:
    engine = make_engine(database, steps, reports)

    with pytest.raises(RunInterruptedError) as raised:
        engine.start_run(SPEC)

    assert [(run.run_id, run.state) for run in list_runs()] == [(raised.value.run_id, INTERRUPTED)]
    assert get_run(raised.value.run_id).state == INTERRUPTED


@pytest.mark.parametrize(
    ("after_review", "state"),
    [
        ([], "ready_for_review"),
        (["approved"], "ready_for_review"),
        (["approved", "exported"], "exported"),
        (["changes_requested"], INTERRUPTED),
    ],
)
def test_a_product_run_rests_at_ready_for_review_until_its_bundle_is_written(
    log: sqlite3.Connection, after_review: list[str], state: str
) -> None:
    ids = submit(log, "run-1")
    write(log, RunReadyForReview(ids=ids, revision=1))
    decisions = {
        "approved": RunApproved(
            ids=ids, decision=AcceptanceDecision(approved=True, revision=1, reason="Correct.")
        ),
        "exported": RunExported(ids=ids, revision=1, bundle_hash=put(log, "bundle")),
        "changes_requested": ChangesRequestedByHuman(
            ids=ids, decision=AcceptanceDecision(approved=False, revision=1, reason="Too slow.")
        ),
    }
    for name in after_review:
        write(log, decisions[name])

    assert list_runs()[0].state == state


# --- title ---


@pytest.mark.parametrize(
    ("text", "title"),
    [("\n  \n  Add two numbers.  \nBoth are integers.", "Add two numbers."), ("  \n ", "")],
)
def test_the_title_skips_blank_lines_and_is_empty_for_a_blank_text(
    log: sqlite3.Connection, text: str, title: str
) -> None:
    submit(log, "run-1", task=PublicTask(task_id=17, text=text, signature=None))

    assert list_runs()[0].task_title == title


def test_a_benchmark_run_ends_at_ready_for_review_with_the_title_of_its_public_task(
    database: Path,
) -> None:
    run_id = make_engine(database, [code_step()]).run_public_task(PUBLIC_TASK)

    [summary] = list_runs()

    assert summary.run_id == run_id
    assert (summary.task_title, summary.state) == (
        "Write a function that adds two numbers.",
        "ready_for_review",
    )
    assert summary.tokens_used == 400  # its calls are found under the engine's key
    assert get_run(run_id).provenance["tokens"] == {"single": 400}


# --- how the functions find the database ---


def test_without_an_installed_database_both_functions_refuse() -> None:
    with pytest.raises(DatabaseNotInstalledError):
        list_runs()
    with pytest.raises(DatabaseNotInstalledError):
        get_run("run-1")


def test_a_database_file_that_does_not_exist_holds_no_runs_and_is_not_created(
    database: Path,
) -> None:
    assert list_runs() == []
    with pytest.raises(KeyError):
        get_run("run-1")
    assert not database.exists()


def test_a_database_file_without_a_schema_holds_no_runs(database: Path) -> None:
    connect(database).close()  # the engine has opened the file but not migrated it yet

    assert list_runs() == []
    with pytest.raises(KeyError):
        get_run("run-1")
    with closing(connect(database)) as conn:
        assert schema_version(conn) == 0  # the read model did not migrate it


@pytest.mark.parametrize("version", [SCHEMA_VERSION - 1, SCHEMA_VERSION + 1])
def test_a_database_with_another_schema_version_is_refused(database: Path, version: int) -> None:
    with closing(connect(database)) as conn:
        conn.execute(f"PRAGMA user_version = {version}")

    with pytest.raises(SchemaVersionError, match=f"schema version {version}"):
        list_runs()


def test_the_connection_of_the_read_model_refuses_to_write(log: sqlite3.Connection) -> None:
    with queries._reading() as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE notes (text TEXT)")


def test_list_runs_does_not_keep_a_writer_waiting_between_its_reads(
    log: sqlite3.Connection, database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    submit(log, "run-1")
    count_tokens = queries._tokens_per_role
    written: list[str] = []
    written_during_the_read: list[list[str]] = []

    def start_another_run() -> None:
        with closing(connect(database)) as conn:
            submit(conn, "run-2")
        written.append("run-2")

    def write_then_count_tokens(conn: sqlite3.Connection) -> dict:
        """Let another connection write between reading the events and the call log."""
        writer = threading.Thread(target=start_another_run)
        writer.start()
        writer.join(timeout=4)  # less than the writer's busy timeout of 5 s
        written_during_the_read.append(list(written))  # taken while list_runs still reads
        return count_tokens(conn)

    monkeypatch.setattr(queries, "_tokens_per_role", write_then_count_tokens)
    assert [run.run_id for run in list_runs()] == ["run-1"]  # the events were read before
    # The commit went through while list_runs was still reading: it held no lock.
    assert written_during_the_read == [["run-2"]]

    monkeypatch.setattr(queries, "_tokens_per_role", count_tokens)
    assert [run.run_id for run in list_runs()] == ["run-1", "run-2"]
