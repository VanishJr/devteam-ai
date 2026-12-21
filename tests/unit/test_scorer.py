"""Tests of the scorer, `devteam score`, and the scores database (backlog B-17).

A sweep is made here the way the sweep runner of B-18 will make it: the engine runs every
entry of a made-up manifest with a stand-in model and a sandbox that only "loads" code, and
the sweep is closed by writing its closing record. Scoring uses a fake sandbox that judges
code by a word in it and never runs it: no network, no Docker. The hidden records are made
up, and every hidden test line, test message and output carries a text that must never
reach the scores database or the output.
"""

import hashlib
import math
import os
import sqlite3
import threading
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from devteam.config import Settings
from devteam.domain.models import (
    CodeRevision,
    ExecutionReport,
    FunctionSignature,
    PublicTask,
    TaskView,
    TestCase,
    TestResult,
)
from devteam.evaluation.manifest import (
    CLOSED_FILE,
    MANIFEST_FILE,
    CountedRun,
    ManifestEntry,
    SweepClosure,
    SweepFileError,
    SweepManifest,
    load_closure,
    load_manifest,
    sweep_folder,
)
from devteam.llm.client import LLMRequest, LLMResponse, RequestPart, TokenUsage
from devteam.orchestrator.engine import Engine, RunInterruptedError
from devteam.orchestrator.launch import database_path
from devteam.orchestrator.roles import ModelCall
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.docker_runner import SandboxUnavailable
from devteam.scoring import hidden_store, scorer
from devteam.scoring.hidden_store import HiddenRecord
from devteam.scoring.scores import (
    compare,
    finished_passes,
    open_scores,
    read_pass,
    scores_path,
)
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

pytestmark = pytest.mark.usefixtures("run_process")

PARAMETERS = {"provider": "scripted", "model": "scripted-llm", "effort": "medium"}
TOKEN_CAP = 30_000
IMAGE = "devteam-sandbox:3@sha256:fake"
DEV = [11, 12, 13]  # 11 and 13 get correct code, 12 wrong code
SWEEP_ID = "sweep-20261221T150000Z-0000000a"
SECRET = "hidden-text-that-must-never-be-stored"


def hidden_record(task_id: int) -> HiddenRecord:
    """A made-up record: two asserts and an MBPP+ script, each with the secret text."""
    marker = f"devteam-marker-{task_id:032x}"
    return HiddenRecord(
        task_id=task_id,
        entry_point="f",
        marker=marker,
        reference_solution=f"# {marker}\ndef f():\n    return 'CORRECT'\n",
        test_imports=["import math"],
        asserts=[f"assert f() == 'CORRECT', '{SECRET}-{n}'" for n in (1, 2)],
        plus_test=f"# {marker}\nassert f() == 'CORRECT', '{SECRET}-plus'\n",
    )


class CodeLLM:
    """Answers each code call from any thread: correct code for tasks 11 and 13."""

    def __init__(self) -> None:
        """Start with no call."""
        self.calls = 0
        self._lock = threading.Lock()

    def count_input_tokens(self, request: LLMRequest) -> int:
        """Count one token per four characters of the prompt, rounded up."""
        return math.ceil(sum(len(part.text) for part in request.parts) / 4)

    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse:
        """Return code that says CORRECT, except for task 12."""
        with self._lock:
            self.calls += 1
        word = "WRONG" if request.parts[0].text.startswith("Task 12:") else "CORRECT"
        code = CodeRevision(code=f"def f():\n    return '{word}'\n").model_dump_json()
        usage = TokenUsage(input_tokens=300, output_tokens=100)
        return LLMResponse(text=code, usage=usage, model_id="scripted-llm", stop="end")


class LoadingSandbox:
    """The run-time sandbox: every code loads. The calls in `fail_calls` fail like Docker."""

    def __init__(self, fail_calls: Sequence[int] = ()) -> None:
        """`fail_calls` are numbers of calls, from 1."""
        self.fail_calls = set(fail_calls)
        self.count = 0
        self._lock = threading.Lock()

    def execute(self, code: str, tests: Sequence, limits: SandboxLimits) -> ExecutionReport:
        """Return a report of a load with no test, or raise for a failing call."""
        with self._lock:
            self.count += 1
            number = self.count
        if number in self.fail_calls:
            raise RuntimeError("the Docker daemon went away")
        return ExecutionReport(
            load_error=None, results=[], end_reason="completed", duration_s=0.1, image="fake"
        )


class StubAuthor:
    """Stand-in for the single agent: the task text is the prompt, the answer is parsed."""

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Ask the model once and parse its answer."""
        request = LLMRequest(
            role="single",
            call_kind="code",
            prompt_version="test-stub",
            parts=[RequestPart(origin="task_field", text=task.text)],
            output_schema=CodeRevision.model_json_schema(),
        )
        return CodeRevision.model_validate_json(call_model(request).text)


class JudgingSandbox:
    """The scoring sandbox. Never runs code: code with the word CORRECT passes every test.

    Every report carries the secret text in its messages and output, as a real failure
    message or a print of the code under test would.
    """

    def __init__(
        self, *, fail_at: int | None = None, image: str = IMAGE, flip: bool = False
    ) -> None:
        """`fail_at`: the call that fails like Docker. `flip`: judge the other way round."""
        self.calls: list[tuple[str, tuple[TestCase, ...], SandboxLimits]] = []
        self.fail_at = fail_at
        self.image = image
        self.flip = flip

    def execute(
        self, code: str, tests: Sequence[TestCase], limits: SandboxLimits
    ) -> ExecutionReport:
        """Judge `code` by its word and report every test with the secret text."""
        self.calls.append((code, tuple(tests), limits))
        if self.fail_at == len(self.calls):
            raise SandboxUnavailable("the Docker daemon went away")
        good = ("CORRECT" in code) != self.flip
        results = [
            TestResult(
                test_id=test.test_id,
                outcome="pass" if good else "fail",
                message="" if good else f"AssertionError: {SECRET}",
                stdout=f"{SECRET}\n"
                + (f"{test.expect_final_line}\n" if good and test.expect_final_line else ""),
                truncated=False,
                duration_s=0.01,
            )
            for test in tests
        ]
        return ExecutionReport(
            load_error=None,
            results=results,
            end_reason="completed",
            duration_s=0.02,
            image=self.image,
        )


class World(SimpleNamespace):
    """The folders of a test."""

    state: Path
    public: Path
    hidden: Path


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """Settings from the environment only, and public and hidden records of the dev tasks."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setitem(hidden_store.HiddenDataSettings.model_config, "env_file", None)
    for name in list(os.environ):
        if name.startswith("DEVTEAM_") or name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name)
    found = World(state=tmp_path / "var", public=tmp_path / "public", hidden=tmp_path / "hidden")
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(found.state))
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(found.public))
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(found.hidden))
    for folder in (found.public, found.hidden):
        folder.mkdir()
    for task_id in DEV:
        task = PublicTask(
            task_id=task_id,
            text=f"Task {task_id}: write f.",
            signature=FunctionSignature(name="f", parameters=[]),
        )
        (found.public / f"{task_id}.json").write_text(task.model_dump_json(), "utf-8")
        (found.hidden / f"{task_id}.json").write_text(
            hidden_record(task_id).model_dump_json(), "utf-8"
        )
    return found


def make_engine(sandbox: LoadingSandbox | None = None) -> Engine:
    """Build an engine on the database of the settings."""
    database = database_path(Settings())
    database.parent.mkdir(parents=True, exist_ok=True)
    return Engine(
        database=database,
        client=CodeLLM(),
        call_parameters=PARAMETERS,
        token_cap=TOKEN_CAP,
        sandbox=sandbox or LoadingSandbox(),
        sandbox_limits=SandboxLimits(timeout_s=5),
        code_author=StubAuthor(),
    )


def write_sweep_file(world: World, name: str, model) -> Path:
    """Write a sweep file as the sweep runner does: indented JSON, `\\n` line ends."""
    path = sweep_folder(world.state, SWEEP_ID) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(model.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def make_sweep(world: World, sandbox: LoadingSandbox | None = None, *, close: bool = True) -> str:
    """Run a sweep over the dev list, one variant, two repetitions, and close it.

    The manifest is written first; the engine then runs its entries in order. If a run is
    interrupted, the sweep stops there and stays open. Returns the sweep id.
    """
    entries = [
        ManifestEntry(task_id=task_id, variant="single-oneshot", repetition=repetition)
        for repetition in (1, 2)
        for task_id in DEV
    ]
    manifest = SweepManifest(
        sweep_id=SWEEP_ID,
        created_at="2026-12-21T15:00:00.000000+00:00",
        task_list="dev",
        task_ids=DEV,
        variants=["single-oneshot"],
        repetitions=2,
        seed=3,
        model="claude-haiku-5-5",
        effort="medium",
        token_cap=TOKEN_CAP,
        concurrency=1,
        max_sweep_usd="25",
        cost_bound_usd="0.09",
        entries=entries,
    )
    manifest_path = write_sweep_file(world, MANIFEST_FILE, manifest)
    engine = make_engine(sandbox)
    runs = []
    for entry in entries:
        task = PublicTask.model_validate_json((world.public / f"{entry.task_id}.json").read_text())
        try:
            run_id = engine.run_in_sweep(
                task, sweep_id=SWEEP_ID, variant=entry.variant, repetition=entry.repetition
            )
        except RunInterruptedError:
            return SWEEP_ID  # the sweep stops at the first failure and stays open
        runs.append(CountedRun(**entry.model_dump(), run_id=run_id))
    if close:
        with closing(connect(database_path(Settings()))) as conn:
            head_seq, head_hash = EventLog(conn).head()
        closure = SweepClosure(
            sweep_id=SWEEP_ID,
            manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            head_seq=head_seq,
            head_hash=head_hash,
            closed_at="2026-12-21T15:05:00.000000+00:00",
            runs=runs,
        )
        write_sweep_file(world, CLOSED_FILE, closure)
    return SWEEP_ID


def score(sandbox: JudgingSandbox | None = None, **target) -> int:
    """Score a sweep or a run with the judging sandbox."""
    sandbox = sandbox or JudgingSandbox()
    return scorer.score_command(sandbox=sandbox, image=sandbox.image, **target)


def scores_db() -> sqlite3.Connection:
    """Open the scores database of the settings."""
    return open_scores(scores_path(Settings()))


# --- B-17: every saved revision of a closed sweep or of one finished run, both suites ---


def test_every_revision_of_a_closed_sweep_is_scored_on_both_suites(world: World) -> None:
    sweep_id = make_sweep(world)
    sandbox = JudgingSandbox()

    exit_code = score(sandbox, sweep=sweep_id)

    with closing(scores_db()) as conn:
        (pass_id,) = finished_passes(conn, "sweep", sweep_id)
        rows = read_pass(conn, pass_id)
    closure = load_closure(world.state, sweep_id)
    assert exit_code == 0
    assert {score.revision.run_id for score in rows} == {run.run_id for run in closure.runs}
    assert len(rows) == 2 * len(closure.runs) == 12
    assert len(sandbox.calls) == 12  # two executions per revision: asserts, then MBPP+
    for score_row in rows:
        good = score_row.revision.task_id != 12
        assert score_row.passed is good
        assert score_row.outcomes == (
            ["pass" if good else "fail"] * (2 if score_row.suite == "asserts" else 1)
        )
    assert {(row.revision.task_id, row.revision.repetition) for row in rows} == {
        (task_id, repetition) for task_id in DEV for repetition in (1, 2)
    }


def test_the_sweep_is_scored_with_the_scoring_time_limit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    sweep_id = make_sweep(world)
    monkeypatch.setenv("DEVTEAM_SCORING_TIMEOUT_S", "42")
    sandbox = JudgingSandbox()

    score(sandbox, sweep=sweep_id)

    assert {limits.timeout_s for _, _, limits in sandbox.calls} == {42}


def test_one_finished_run_is_scored(world: World) -> None:
    task = PublicTask.model_validate_json((world.public / "11.json").read_text("utf-8"))
    run_id = make_engine().run_public_task(task)

    exit_code = score(run=run_id)

    with closing(scores_db()) as conn:
        (pass_id,) = finished_passes(conn, "run", run_id)
        rows = read_pass(conn, pass_id)
    assert exit_code == 0
    assert [(row.revision.run_id, row.revision.revision, row.suite) for row in rows] == [
        (run_id, 1, "asserts"),
        (run_id, 1, "plus"),
    ]
    assert all(row.passed for row in rows)
    assert rows[0].revision.repetition is None  # a run outside a sweep


def test_one_run_of_a_closed_sweep_can_be_scored(world: World) -> None:
    sweep_id = make_sweep(world)
    run_id = load_closure(world.state, sweep_id).runs[1].run_id

    exit_code = score(run=run_id)

    assert exit_code == 0


# --- B-17: a separate database with test numbers and outcomes only ---


def test_the_scores_database_holds_no_test_text_or_message(world: World, capsys) -> None:
    sweep_id = make_sweep(world)

    score(sweep=sweep_id)

    output = capsys.readouterr()
    with closing(scores_db()) as conn:
        dump = "\n".join(conn.iterdump())
    raw = scores_path(Settings()).read_bytes()
    for text in (SECRET, "assert f()", "devteam-marker", "import math"):
        assert text not in dump
        assert text.encode() not in raw
        assert text not in output.out + output.err


def test_the_scores_are_in_their_own_database_file(world: World) -> None:
    sweep_id = make_sweep(world)

    score(sweep=sweep_id)

    with closing(connect(database_path(Settings()))) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert scores_path(Settings()) != database_path(Settings())
    assert not tables & {"passes", "suite_scores", "finished_passes"}


def test_the_scores_database_is_append_only(world: World) -> None:
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        for statement in (
            "UPDATE suite_scores SET passed = 1",
            "DELETE FROM suite_scores",
            "UPDATE passes SET image = 'other'",
            "DELETE FROM finished_passes",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(statement)


def test_a_timeout_is_stored_as_not_passed_with_its_end_reason(world: World) -> None:
    sweep_id = make_sweep(world)

    class TimingOut(JudgingSandbox):
        def execute(self, code, tests, limits):
            report = super().execute(code, tests, limits)
            results = [
                result.model_copy(update={"outcome": "timeout"}) for result in report.results
            ]
            return report.model_copy(update={"results": results, "end_reason": "timeout"})

    score(TimingOut(), sweep=sweep_id)

    with closing(scores_db()) as conn:
        rows = read_pass(conn, 1)
    assert {(row.passed, row.end_reason) for row in rows} == {(False, "timeout")}


# --- B-17: the command refuses a sweep that is not closed ---


def test_a_sweep_that_is_not_closed_is_refused(world: World, capsys) -> None:
    sweep_id = make_sweep(world, LoadingSandbox(fail_calls=[2]))  # stopped: stays open
    sandbox = JudgingSandbox()

    exit_code = score(sandbox, sweep=sweep_id)

    assert exit_code == 1
    assert f"sweep {sweep_id} is not closed" in capsys.readouterr().err
    assert sandbox.calls == []
    assert not scores_path(Settings()).exists()


def test_a_run_of_a_sweep_that_is_not_closed_is_refused(world: World, capsys) -> None:
    make_sweep(world, LoadingSandbox(fail_calls=[3]))
    run_id = next(event.run_id for event in _events() if event.event_type == "run_ready_for_review")

    exit_code = score(run=run_id)

    assert exit_code == 1
    assert "is not closed" in capsys.readouterr().err


def test_a_sweep_whose_manifest_changed_after_closing_is_refused(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    path = sweep_folder(world.state, sweep_id) / MANIFEST_FILE
    path.write_bytes(path.read_bytes() + b"\n")

    exit_code = score(sweep=sweep_id)

    assert exit_code == 1
    assert "manifest of sweep" in capsys.readouterr().err


def test_a_sweep_with_events_after_closing_is_refused(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    task = PublicTask.model_validate_json((world.public / "11.json").read_text("utf-8"))
    make_engine().run_in_sweep(task, sweep_id=sweep_id, variant="single-oneshot", repetition=1)

    exit_code = score(sweep=sweep_id)

    assert exit_code == 1
    assert "has events after it was closed" in capsys.readouterr().err


def test_a_sweep_whose_recorded_head_is_not_in_the_log_is_refused(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    path = sweep_folder(world.state, sweep_id) / CLOSED_FILE
    closure = load_closure(world.state, sweep_id)
    forged = SweepClosure(**(closure.model_dump() | {"head_hash": "0" * 64}))
    path.write_text(forged.model_dump_json(indent=2) + "\n", encoding="utf-8")

    exit_code = score(sweep=sweep_id)

    assert exit_code == 1
    assert "does not hold the head recorded" in capsys.readouterr().err


def test_a_run_that_is_not_a_finished_benchmark_run_is_refused(world: World, capsys) -> None:
    make_sweep(world, LoadingSandbox(fail_calls=[1]))
    interrupted = next(event.run_id for event in _events() if event.event_type == "task_submitted")

    exit_code = score(run=interrupted)
    unknown = score(run="no-such-run")

    message = capsys.readouterr().err
    assert (exit_code, unknown) == (1, 1)
    assert f"run {interrupted} has not finished" in message
    assert "there is no run 'no-such-run'" in message


def test_a_product_run_is_refused(world: World, capsys) -> None:
    from devteam.domain.models import TaskSpec

    run_id = make_engine().start_run(TaskSpec(specification="Write f that returns 1."))

    exit_code = score(run=run_id)

    assert exit_code == 1
    assert "is a product run: it has no hidden tests" in capsys.readouterr().err


def test_a_task_without_a_hidden_record_is_refused_before_a_pass_starts(
    world: World, capsys
) -> None:
    sweep_id = make_sweep(world)
    (world.hidden / "12.json").unlink()
    sandbox = JudgingSandbox()

    exit_code = score(sandbox, sweep=sweep_id)

    assert exit_code == 1
    assert "no hidden record for task 12" in capsys.readouterr().err
    assert sandbox.calls == []
    assert not scores_path(Settings()).exists()


def test_the_command_needs_either_a_sweep_or_a_run(world: World, capsys) -> None:
    assert scorer.score_command() == 1
    assert scorer.score_command(sweep="a", run="b") == 1
    assert capsys.readouterr().err.count("give either --sweep or --run") == 2


# --- B-17: scoring the same sweep twice gives identical results ---


def test_scoring_a_sweep_twice_gives_identical_results(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    capsys.readouterr()

    exit_code = score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        first, second = (
            read_pass(conn, pass_id) for pass_id in finished_passes(conn, "sweep", sweep_id)
        )
    assert exit_code == 0
    assert first == second
    assert compare(first, second) == []
    assert "Same results as pass 1." in capsys.readouterr().out


def test_a_difference_between_two_passes_is_printed(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    capsys.readouterr()

    score(JudgingSandbox(flip=True), sweep=sweep_id)

    out = capsys.readouterr().out
    assert "12 difference(s) from pass 1:" in out
    assert "passed: True -> False" in out and "passed: False -> True" in out


# --- A pass that stops does not count ---


def test_a_docker_failure_stops_the_pass_and_it_does_not_count(world: World, capsys) -> None:
    sweep_id = make_sweep(world)

    exit_code = score(JudgingSandbox(fail_at=3), sweep=sweep_id)
    message = capsys.readouterr().err
    again = score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        complete = finished_passes(conn, "sweep", sweep_id)
    assert exit_code == 1
    assert "Docker failed" in message and "does not count" in message
    assert again == 0
    assert complete == [2]  # pass 1 stopped part way and never counts


def test_an_image_that_changes_during_the_pass_stops_it(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    sandbox = JudgingSandbox(image="devteam-sandbox:3@sha256:other")

    exit_code = scorer.score_command(sweep=sweep_id, sandbox=sandbox, image=IMAGE)

    with closing(scores_db()) as conn:
        complete = finished_passes(conn, "sweep", sweep_id)
    assert exit_code == 1
    assert "the sandbox image changed during the pass" in capsys.readouterr().err
    assert complete == []


def test_docker_not_running_is_refused_before_a_pass_starts(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    sweep_id = make_sweep(world)

    def no_docker(self) -> str:
        raise SandboxUnavailable("Docker is not running")

    monkeypatch.setattr(scorer.DockerSandbox, "image_ref", no_docker)

    exit_code = scorer.score_command(sweep=sweep_id)

    assert exit_code == 1
    assert "Docker is not running" in capsys.readouterr().err
    assert not scores_path(Settings()).exists()


# --- The record of a closed sweep (evaluation.manifest) ---


def test_the_sweep_files_load_back(world: World) -> None:
    sweep_id = make_sweep(world)

    manifest = load_manifest(world.state, sweep_id)
    closure = load_closure(world.state, sweep_id)

    assert closure is not None and closure.matches(manifest)
    assert len(closure.runs) == len(manifest.entries) == 6


@pytest.mark.parametrize("name", [MANIFEST_FILE, CLOSED_FILE])
def test_a_damaged_sweep_file_is_refused_without_quoting_it(
    world: World, name: str, capsys
) -> None:
    sweep_id = make_sweep(world)
    (sweep_folder(world.state, sweep_id) / name).write_text(f'{{"sweep_id": "{SECRET}"}}', "utf-8")

    exit_code = score(sweep=sweep_id)

    message = capsys.readouterr().err
    assert exit_code == 1
    assert "is damaged" in message and SECRET not in message


@pytest.mark.parametrize(
    "change",
    [
        lambda entries: entries[:-1],  # an entry is missing
        lambda entries: [*entries, entries[0]],  # an entry is there twice
        lambda entries: list(reversed(entries)),  # repetition 2 before repetition 1
    ],
)
def test_a_manifest_without_every_run_once_in_order_is_refused(world: World, change) -> None:
    fields = load_manifest(world.state, make_sweep(world)).model_dump()

    with pytest.raises(ValueError, match="every run once"):
        SweepManifest(**(fields | {"entries": change(fields["entries"])}))


def test_a_closure_that_names_other_entries_does_not_match(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    closure = load_closure(world.state, sweep_id)
    write_sweep_file(
        world,
        CLOSED_FILE,
        SweepClosure(**(closure.model_dump() | {"runs": closure.model_dump()["runs"][1:]})),
    )

    exit_code = score(sweep=sweep_id)

    assert exit_code == 1
    assert "does not fit its manifest" in capsys.readouterr().err


@pytest.mark.parametrize("sweep_id", ["../../outside", "sweep-1", "sweep-20261221T153000Z-XYZ"])
def test_a_malformed_sweep_id_is_refused(world: World, sweep_id: str, capsys) -> None:
    with pytest.raises(SweepFileError, match="is not a sweep id"):
        sweep_folder(world.state, sweep_id)

    assert score(sweep=sweep_id) == 1
    assert "is not a sweep id" in capsys.readouterr().err


def _events() -> list:
    """Every event of the run-time database, as stored."""
    with closing(connect(database_path(Settings()))) as conn:
        return EventLog(conn).read_all()
