"""Tests of the engine (backlog B-10): a run of `single-oneshot`, its events and artifacts.

The model is the scripted LLM and the sandbox is the fake sandbox: no network, no Docker,
and no code is run. The code author is a stand-in written here. No prompt template may
exist before B-09, so its only prompt part is the task text, and it parses the response as
a `CodeRevision`.
"""

import copy
import sys
import types
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from devteam.domain.events import (
    LoadChecked,
    RevisionCreated,
    RunBudgetExhausted,
    RunEvent,
    RunFailed,
    RunReadyForReview,
    TaskSubmitted,
    read_event,
)
from devteam.domain.models import (
    CodeRevision,
    ExecutionReport,
    FunctionSignature,
    PublicTask,
    TaskSpec,
    TaskView,
)
from devteam.llm.call_log import RunKey, read_calls
from devteam.llm.client import LLMRequest, RequestPart, TokenUsage
from devteam.llm.fake import ScriptedLLM, Session, SessionStep
from devteam.llm.gateway import ProviderError
from devteam.orchestrator import engine as engine_module
from devteam.orchestrator.engine import (
    Engine,
    EngineNotInstalledError,
    RunInterruptedError,
    install_engine,
    start_run,
)
from devteam.orchestrator.roles import MalformedOutputError, ModelCall
from devteam.orchestrator.scoring_guard import ScoringModuleLoadedError
from devteam.orchestrator.state_machine import ForbiddenTransition, State, Trigger, next_state
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.fake import FakeSandbox, SandboxCall
from devteam.storage.artifacts import ArtifactStore
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

# Every test here runs as a run process with no engine installed (tests/conftest.py).
pytestmark = pytest.mark.usefixtures("run_process")

CODE = "def add(a, b):\n    return a + b\n"
HELD_BACK_CHECK = "assert add(-1, 1) == 0"
SPEC = TaskSpec(
    specification="Write add(a, b) that returns the sum of two numbers.",
    signature=FunctionSignature(name="add", parameters=["a", "b"]),
    visible_examples=["add(1, 2) == 3"],
    held_back_checks=[HELD_BACK_CHECK],
)
PUBLIC_TASK = PublicTask(
    task_id=17,
    text="Write a function that adds two numbers.",
    signature=FunctionSignature(name="add", parameters=["a", "b"]),
)
PARAMETERS = {"provider": "scripted", "model": "scripted-llm", "effort": "medium"}
TOKEN_CAP = 30_000
LIMITS = SandboxLimits(timeout_s=5)


def report(load_error: str | None = None, end_reason: str = "completed") -> ExecutionReport:
    """An execution report of a load with no test."""
    return ExecutionReport(
        load_error=load_error, results=[], end_reason=end_reason, duration_s=0.1, image="fake"
    )


def code_step(
    text: str = CodeRevision(code=CODE).model_dump_json(),
    input_tokens: int = 300,
    output_tokens: int = 100,
    stop: str = "end",
) -> SessionStep:
    """A scripted answer to the code author's call."""
    usage = TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens)
    return SessionStep(role="single", call_kind="code", text=text, usage=usage, stop=stop)


class StubAuthor:
    """Stand-in for the single agent of B-16. It writes no template: the task is the prompt."""

    def __init__(self) -> None:
        """Remember every task view the engine hands over."""
        self.seen: list[TaskView] = []

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Ask the model once and parse its answer; no repair call."""
        self.seen.append(task)
        request = LLMRequest(
            role="single",
            call_kind="code",
            prompt_version="test-stub",
            parts=[RequestPart(origin="task_field", text=task.text)],
            output_schema=CodeRevision.model_json_schema(),
        )
        response = call_model(request)
        try:
            return CodeRevision.model_validate_json(response.text)
        except ValidationError as error:
            raise MalformedOutputError(str(error)) from error


@dataclass
class Setup:
    """An engine with its scripted parts, so a test can check what each part saw."""

    engine: Engine
    llm: ScriptedLLM
    sandbox: FakeSandbox
    author: StubAuthor
    database: Path


def make(
    tmp_path: Path,
    steps: list[SessionStep],
    reports: list[ExecutionReport] | None = None,
    token_cap: int = TOKEN_CAP,
) -> Setup:
    """Build an engine on a new database with a scripted session and sandbox reports."""
    llm = ScriptedLLM(Session(steps=steps))
    sandbox = FakeSandbox([report()] if reports is None else reports)
    author = StubAuthor()
    database = tmp_path / "devteam.db"
    engine = Engine(
        database=database,
        client=llm,
        call_parameters=PARAMETERS,
        token_cap=token_cap,
        sandbox=sandbox,
        sandbox_limits=LIMITS,
        code_author=author,
    )
    return Setup(engine, llm, sandbox, author, database)


def events_of(database: Path, run_id: str | None = None) -> list[RunEvent]:
    """Read the events of one run, or of the whole log, back into their classes."""
    with closing(connect(database)) as conn:
        log = EventLog(conn)
        stored = log.read_all() if run_id is None else log.read_run(run_id)
        return [read_event(event) for event in stored]


def artifact(database: Path, artifact_hash: str) -> tuple[str, list[str]]:
    """Return an artifact's text and the LLM calls linked to it."""
    with closing(connect(database)) as conn:
        store = ArtifactStore(conn)
        return store.get_text(artifact_hash), store.llm_calls(artifact_hash)


def types_of(events: list[RunEvent]) -> list[str]:
    """The event types, in order."""
    return [event.event_type for event in events]


def test_a_single_oneshot_run_writes_one_event_per_step(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step()])

    run_id = setup.engine.start_run(SPEC)

    events = events_of(setup.database, run_id)
    assert types_of(events) == [
        "task_submitted",
        "revision_created",
        "load_checked",
        "run_ready_for_review",
    ]
    submitted, revision, load, ready = events
    assert isinstance(submitted, TaskSubmitted)
    assert (submitted.variant, submitted.mode) == ("single-oneshot", "product")
    assert isinstance(revision, RevisionCreated) and revision.revision == 1
    assert isinstance(load, LoadChecked) and (load.revision, load.loaded) == (1, True)
    assert isinstance(ready, RunReadyForReview) and ready.revision == 1


def test_every_event_of_a_product_run_carries_its_project_task_attempt_and_run(
    tmp_path: Path,
) -> None:
    setup = make(tmp_path, [code_step()])

    run_id = setup.engine.start_run(SPEC)

    events = events_of(setup.database, run_id)
    ids = events[0].ids
    assert all(event.ids == ids for event in events)
    assert ids.project_id == "default"
    assert ids.run_id == run_id
    assert len({ids.task_id, ids.attempt_id, ids.run_id}) == 3
    assert (ids.parent_attempt_id, ids.retry_from_seq) == (None, None)


def test_a_benchmark_run_carries_the_mbpp_task_id_and_ends_at_ready_for_review(
    tmp_path: Path,
) -> None:
    setup = make(tmp_path, [code_step()])

    run_id = setup.engine.run_public_task(PUBLIC_TASK)

    events = events_of(setup.database, run_id)
    assert all(event.ids.project_id == "benchmark" for event in events)
    assert all(event.ids.task_id == "17" for event in events)
    assert all(event.ids.attempt_id and event.ids.run_id == run_id for event in events)
    assert events[0].mode == "benchmark"
    assert types_of(events)[-1] == "run_ready_for_review"
    assert setup.author.seen == [TaskView.from_public_task(PUBLIC_TASK)]


def test_the_task_and_the_revision_are_stored_as_artifacts(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step()])

    run_id = setup.engine.start_run(SPEC)

    submitted, revision, *_ = events_of(setup.database, run_id)
    task_text, task_calls = artifact(setup.database, submitted.task_hash)
    assert TaskSpec.model_validate_json(task_text) == SPEC
    assert task_calls == []
    code, code_calls = artifact(setup.database, revision.code_hash)
    assert code == CODE
    assert code_calls == [revision.llm_call_id]


def test_the_model_is_called_only_through_the_gateway_with_the_run_cap(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step()])

    run_id = setup.engine.start_run(SPEC)

    _, revision, *_ = events_of(setup.database, run_id)
    with closing(connect(setup.database)) as conn:
        [logged] = read_calls(conn, run_id)  # a run outside a sweep is a sweep of its own
    assert len(setup.llm.calls) == 1
    assert len(setup.llm.counted) == 1  # the gateway counted the input before the call
    assert logged.call_id == revision.llm_call_id
    assert logged.parameters == {**PARAMETERS, "token_cap": TOKEN_CAP}
    assert setup.llm.calls[0].max_output_tokens <= TOKEN_CAP


def test_tokens_used_is_the_ledger_total_when_the_revision_is_saved(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step(input_tokens=420, output_tokens=95)])

    run_id = setup.engine.start_run(SPEC)

    revision = events_of(setup.database, run_id)[1]
    assert revision.tokens_used == 515


def test_the_code_author_sees_the_task_view_and_no_held_back_check_or_id(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step()])

    run_id = setup.engine.start_run(SPEC)

    assert setup.author.seen == [TaskView.from_spec(SPEC)]
    ids = events_of(setup.database, run_id)[0].ids
    prompt = " ".join(part.text for call in setup.llm.calls for part in call.request.parts)
    for hidden in (HELD_BACK_CHECK, ids.task_id, ids.attempt_id, ids.run_id):
        assert hidden not in prompt


def test_the_revision_is_loaded_in_the_sandbox_with_no_test(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step()])

    run_id = setup.engine.start_run(SPEC)

    assert setup.sandbox.calls == [SandboxCall(code=CODE, tests=(), limits=LIMITS)]
    load = events_of(setup.database, run_id)[2]
    report_text, report_calls = artifact(setup.database, load.report_hash)
    assert ExecutionReport.model_validate_json(report_text) == report()
    assert report_calls == []


@pytest.mark.parametrize(
    ("load_error", "end_reason"),
    [
        ("SyntaxError: invalid syntax", "completed"),
        (None, "timeout"),
        (None, "out_of_memory"),
        (None, "crashed"),
    ],
)
def test_code_that_does_not_load_or_does_not_finish_loading_is_not_loaded(
    tmp_path: Path, load_error: str | None, end_reason: str
) -> None:
    setup = make(tmp_path, [code_step()], reports=[report(load_error, end_reason)])

    run_id = setup.engine.start_run(SPEC)

    events = events_of(setup.database, run_id)
    assert events[2].loaded is False
    assert types_of(events)[-1] == "run_ready_for_review"


def test_malformed_output_ends_the_run_as_failed(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step(text="this is not a code revision")], reports=[])

    run_id = setup.engine.start_run(SPEC)

    events = events_of(setup.database, run_id)
    assert types_of(events) == ["task_submitted", "run_failed"]
    assert isinstance(events[1], RunFailed) and events[1].reason == "malformed_output"
    assert setup.sandbox.calls == []


def test_a_call_refused_by_the_budget_ends_the_run_as_budget_exhausted(tmp_path: Path) -> None:
    # With a cap of 2,000 tokens, any input leaves less than 2,000 for the response.
    setup = make(tmp_path, [code_step()], reports=[], token_cap=2000)

    run_id = setup.engine.start_run(SPEC)

    events = events_of(setup.database, run_id)
    assert types_of(events) == ["task_submitted", "run_budget_exhausted"]
    assert isinstance(events[1], RunBudgetExhausted) and events[1].final_revision is None
    assert setup.llm.calls == []


def test_a_cut_off_response_that_uses_up_the_budget_ends_the_run_without_a_revision(
    tmp_path: Path,
) -> None:
    cut_off = code_step(text='{"code": "def add(a', output_tokens=28_000, stop="max_tokens")
    setup = make(tmp_path, [cut_off], reports=[])

    run_id = setup.engine.start_run(SPEC)

    events = events_of(setup.database, run_id)
    assert types_of(events) == ["task_submitted", "run_budget_exhausted"]
    assert events[1].final_revision is None
    with closing(connect(setup.database)) as conn:
        assert len(read_calls(conn, run_id)) == 1  # the paid response stays in the call log


def test_a_provider_error_leaves_the_run_interrupted_and_names_it(tmp_path: Path) -> None:
    failing = SessionStep(role="single", call_kind="code", error="fatal")
    setup = make(tmp_path, [failing], reports=[])

    with pytest.raises(RunInterruptedError) as raised:
        setup.engine.start_run(SPEC)

    events = events_of(setup.database)
    assert types_of(events) == ["task_submitted"]
    assert raised.value.run_id == events[0].ids.run_id
    assert isinstance(raised.value.__cause__, ProviderError)


class BrokenSandbox:
    """A sandbox whose Docker daemon does not answer."""

    def execute(self, code: str, tests: Sequence[object], limits: SandboxLimits) -> ExecutionReport:
        """Fail like a Docker daemon that is down."""
        raise RuntimeError("the Docker daemon does not answer")


def test_a_sandbox_error_leaves_the_run_interrupted_after_its_revision(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step()], reports=[])
    setup.engine._sandbox = BrokenSandbox()

    with pytest.raises(RunInterruptedError) as raised:
        setup.engine.start_run(SPEC)

    events = events_of(setup.database)
    assert types_of(events) == ["task_submitted", "revision_created"]
    assert raised.value.run_id == events[0].ids.run_id
    assert isinstance(raised.value.__cause__, RuntimeError)


def test_an_interrupted_run_keeps_its_id_when_the_error_is_copied() -> None:
    error = RunInterruptedError("run-7")

    copied = copy.copy(error)

    assert (copied.run_id, str(copied)) == ("run-7", str(error))


def test_a_step_the_state_table_forbids_writes_none_of_its_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = make(tmp_path, [code_step()])

    def refuse_the_first_revision(state: State, trigger: Trigger, **switches: Any) -> State:
        """The state table, except that it forbids the step from the first revision."""
        if trigger is Trigger.FIRST_REVISION_WRITTEN:
            raise ForbiddenTransition("refused by this test")
        return next_state(state, trigger, **switches)

    monkeypatch.setattr(engine_module, "next_state", refuse_the_first_revision)

    with pytest.raises(RunInterruptedError) as raised:
        setup.engine.start_run(SPEC)

    assert isinstance(raised.value.__cause__, ForbiddenTransition)
    assert types_of(events_of(setup.database)) == ["task_submitted"]
    assert setup.sandbox.calls == []


class ClientThatCannotCount:
    """A client the gateway refuses: it cannot count input tokens for the budget."""

    def complete(self, request: LLMRequest, max_output_tokens: int) -> None:
        """Never reached."""
        raise AssertionError("the gateway should refuse this client before any call")


def test_a_setup_error_leaves_no_run_behind(tmp_path: Path) -> None:
    setup = make(tmp_path, [])
    setup.engine._client = ClientThatCannotCount()

    with pytest.raises(TypeError, match="count input tokens"):
        setup.engine.start_run(SPEC)

    assert events_of(setup.database) == []


def test_call_parameters_may_not_bring_their_own_token_cap(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="token_cap"):
        Engine(
            database=tmp_path / "devteam.db",
            client=ScriptedLLM(Session(steps=[])),
            call_parameters={**PARAMETERS, "token_cap": 1},
            token_cap=TOKEN_CAP,
            sandbox=FakeSandbox([]),
            sandbox_limits=LIMITS,
            code_author=StubAuthor(),
        )


def test_two_runs_of_the_same_task_never_share_an_answer(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step(), code_step()], reports=[report(), report()])

    first = setup.engine.start_run(SPEC)
    second = setup.engine.start_run(SPEC)

    assert len(setup.llm.calls) == 2
    with closing(connect(setup.database)) as conn:
        assert len(read_calls(conn, first)) == len(read_calls(conn, second)) == 1


@pytest.mark.parametrize(
    ("variant", "error"),
    [
        ("single-iter", NotImplementedError),
        ("team-notester", NotImplementedError),
        ("team-noplanner", NotImplementedError),
        ("team", NotImplementedError),
        ("no-such-variant", ValueError),
    ],
)
def test_a_variant_that_cannot_run_yet_is_refused_before_anything_is_written(
    tmp_path: Path, variant: str, error: type[Exception]
) -> None:
    setup = make(tmp_path, [code_step()])

    with pytest.raises(error):
        setup.engine.start_run(SPEC, variant)

    assert not setup.database.exists()
    assert setup.llm.counted == []


@pytest.mark.parametrize("module", ["devteam.scoring", "devteam.benchmark.split.records"])
def test_a_run_does_not_start_when_a_scoring_module_is_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str
) -> None:
    setup = make(tmp_path, [code_step()])
    monkeypatch.setitem(sys.modules, module, types.ModuleType(module))

    with pytest.raises(ScoringModuleLoadedError, match=module):
        setup.engine.start_run(SPEC)
    with pytest.raises(ScoringModuleLoadedError, match=module):
        setup.engine.run_public_task(PUBLIC_TASK)

    assert not setup.database.exists()
    assert setup.llm.counted == []


def test_start_run_uses_the_installed_engine(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step()])
    install_engine(setup.engine)

    run_id = start_run(SPEC, "single-oneshot")

    assert types_of(events_of(setup.database, run_id))[-1] == "run_ready_for_review"


def test_start_run_without_an_installed_engine_is_refused() -> None:
    with pytest.raises(EngineNotInstalledError):
        start_run(SPEC)


# --- Runs of a sweep (B-18) ---

SWEEP = "sweep-1"


def run_in_sweep(setup: Setup, repetition: int = 1, **start: int) -> str:
    """Run single-oneshot on the public task as one run of the sweep SWEEP."""
    return setup.engine.run_in_sweep(
        PUBLIC_TASK, sweep_id=SWEEP, variant="single-oneshot", repetition=repetition, **start
    )


def test_a_run_of_a_sweep_is_keyed_by_sweep_task_variant_and_repetition_in_the_sweep_project(
    tmp_path: Path,
) -> None:
    setup = make(tmp_path, [code_step()])

    run_id = run_in_sweep(setup, repetition=2)

    events = events_of(setup.database, run_id)
    assert types_of(events)[-1] == "run_ready_for_review"
    assert all(event.ids.project_id == SWEEP for event in events)
    assert all(event.ids.task_id == "17" and event.ids.run_id == run_id for event in events)
    submitted = events[0]
    assert isinstance(submitted, TaskSubmitted)
    assert (submitted.sweep_id, submitted.repetition) == (SWEEP, 2)
    assert submitted.start is None  # a first start stores no start number
    assert (submitted.variant, submitted.mode) == ("single-oneshot", "benchmark")
    with closing(connect(setup.database)) as conn:
        [logged] = read_calls(conn, SWEEP)
        assert read_calls(conn, run_id) == []  # the run is not a sweep of its own
    assert logged.run == RunKey(
        sweep_id=SWEEP, task_id="17", variant="single-oneshot", repetition=2
    )
    assert logged.call_id == events[1].llm_call_id
    assert setup.author.seen == [TaskView.from_public_task(PUBLIC_TASK)]


def test_a_run_of_a_sweep_started_again_with_the_same_key_makes_no_second_provider_call(
    tmp_path: Path,
) -> None:
    setup = make(tmp_path, [code_step()])  # the session has one answer, for one call
    setup.engine._sandbox = BrokenSandbox()  # the first start stops after the model answered
    with pytest.raises(RunInterruptedError) as raised:
        run_in_sweep(setup)
    setup.engine._sandbox = setup.sandbox

    second = run_in_sweep(setup)

    assert len(setup.llm.calls) == len(setup.llm.counted) == 1
    first = events_of(setup.database, raised.value.run_id)
    again = events_of(setup.database, second)
    assert second != raised.value.run_id
    assert types_of(first) == ["task_submitted", "revision_created"]
    assert types_of(again)[-1] == "run_ready_for_review"
    assert again[1].llm_call_id == first[1].llm_call_id  # the stored answer
    assert again[1].tokens_used == first[1].tokens_used  # its tokens are counted once
    with closing(connect(setup.database)) as conn:
        assert len(read_calls(conn, SWEEP)) == 1


def test_another_repetition_of_a_sweep_calls_the_provider_again_for_the_same_prompt(
    tmp_path: Path,
) -> None:
    setup = make(tmp_path, [code_step(), code_step()], reports=[report(), report()])

    run_in_sweep(setup, repetition=1)
    run_in_sweep(setup, repetition=2)

    assert len(setup.llm.calls) == 2
    with closing(connect(setup.database)) as conn:
        first, second = read_calls(conn, SWEEP)
    assert (first.run.repetition, second.run.repetition) == (1, 2)
    assert first.request == second.request


def test_a_voided_run_started_again_with_the_next_start_number_begins_fresh(
    tmp_path: Path,
) -> None:
    steps = [code_step(input_tokens=420, output_tokens=95), code_step()]
    setup = make(tmp_path, steps)
    setup.engine._sandbox = BrokenSandbox()  # the first start stops after the model answered
    with pytest.raises(RunInterruptedError) as raised:
        run_in_sweep(setup)
    setup.engine._sandbox = setup.sandbox

    again = run_in_sweep(setup, start=2)

    assert len(setup.llm.calls) == 2  # the answer of the voided run is not reused
    voided = events_of(setup.database, raised.value.run_id)
    fresh = events_of(setup.database, again)
    assert (voided[0].start, fresh[0].start) == (None, 2)
    assert (voided[0].sweep_id, voided[0].repetition) == (fresh[0].sweep_id, fresh[0].repetition)
    assert types_of(fresh)[-1] == "run_ready_for_review"
    assert fresh[1].llm_call_id != voided[1].llm_call_id
    assert (voided[1].tokens_used, fresh[1].tokens_used) == (515, 400)  # the ledger began at zero
    with closing(connect(setup.database)) as conn:
        calls = read_calls(conn, SWEEP)  # both starts are under the official sweep id
    assert [(call.run.start, call.step, call.attempt) for call in calls] == [
        (None, 1, 1),
        (2, 1, 2),
    ]


def test_each_start_number_of_a_sweep_keeps_its_own_answers(tmp_path: Path) -> None:
    setup = make(tmp_path, [code_step(), code_step()], reports=[report()] * 4)
    first = run_in_sweep(setup)  # start 1 unless told otherwise
    second = run_in_sweep(setup, start=2)

    again = [run_in_sweep(setup, start=1), run_in_sweep(setup, start=2)]

    assert len(setup.llm.calls) == 2  # started again with its own key, each start is answered
    calls = [events_of(setup.database, run_id)[1].llm_call_id for run_id in (first, second, *again)]
    assert calls[0] != calls[1]
    assert calls[2:] == calls[:2]


@pytest.mark.parametrize("start", [0, -1, True, "2", 1.0, None])
def test_a_run_of_a_sweep_with_a_bad_start_number_writes_nothing(
    tmp_path: Path, start: object
) -> None:
    setup = make(tmp_path, [code_step()])

    with pytest.raises(ValueError, match="start must be a positive int"):
        run_in_sweep(setup, start=start)

    assert not setup.database.exists()
    assert setup.llm.counted == []


@pytest.mark.parametrize(
    ("sweep_id", "repetition"),
    [
        ("", 1),
        ("   ", 1),
        (17, 1),
        ("benchmark", 1),  # the project of benchmark runs outside a sweep
        ("default", 1),  # the project of product runs
        (SWEEP, 0),
        (SWEEP, -1),
        (SWEEP, True),
        (SWEEP, "2"),
        (SWEEP, 1.0),
    ],
)
def test_a_run_of_a_sweep_with_a_bad_sweep_id_or_repetition_writes_nothing(
    tmp_path: Path, sweep_id: object, repetition: object
) -> None:
    setup = make(tmp_path, [code_step()])

    with pytest.raises(ValueError):
        setup.engine.run_in_sweep(
            PUBLIC_TASK, sweep_id=sweep_id, variant="single-oneshot", repetition=repetition
        )

    assert not setup.database.exists()
    assert setup.llm.counted == []


@pytest.mark.parametrize(
    ("variant", "error"), [("team", NotImplementedError), ("no-such-variant", ValueError)]
)
def test_a_run_of_a_sweep_refuses_a_variant_that_cannot_run_before_anything_is_written(
    tmp_path: Path, variant: str, error: type[Exception]
) -> None:
    setup = make(tmp_path, [code_step()])

    with pytest.raises(error):
        setup.engine.run_in_sweep(PUBLIC_TASK, sweep_id=SWEEP, variant=variant, repetition=1)

    assert not setup.database.exists()


def test_a_run_outside_a_sweep_keeps_its_key_and_its_task_submitted_payload(
    tmp_path: Path,
) -> None:
    setup = make(tmp_path, [code_step(), code_step()], reports=[report(), report()])

    run_ids = [setup.engine.start_run(SPEC), setup.engine.run_public_task(PUBLIC_TASK)]

    with closing(connect(setup.database)) as conn:
        for run_id in run_ids:
            submitted = EventLog(conn).read_run(run_id)[0]
            assert set(submitted.payload) == {"task_hash", "variant", "mode"}
            [logged] = read_calls(conn, run_id)  # still a sweep of its own
            assert logged.run == RunKey(
                sweep_id=run_id,
                task_id=submitted.task_id,
                variant="single-oneshot",
                repetition=1,
            )
