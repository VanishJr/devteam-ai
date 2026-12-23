"""Tests of the scorer, `devteam score`, and the scores database (backlog B-17).

A sweep is made here the way the sweep runner of B-18 will make it: the engine runs every
entry of a made-up manifest with a stand-in model and a sandbox that only "loads" code, and
the sweep is closed by writing its closing record. Scoring uses a fake sandbox that judges
code by a word in it and never runs it: no network, no Docker. The hidden records are made
up, and every hidden test line, test message and output carries a text that must never
reach the scores database or the output.
"""

import dataclasses
import errno
import hashlib
import math
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from devteam.benchmark import public
from devteam.config import Settings
from devteam.domain.events import (
    EventIds,
    RevisionCreated,
    RunReadyForReview,
    TaskSubmitted,
)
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
from devteam.scoring import scores as scores_database
from devteam.scoring.hidden_store import HiddenRecord
from devteam.scoring.scores import (
    RevisionKey,
    ScoresDatabaseError,
    SuiteScore,
    compare,
    finished_passes,
    open_scores,
    read_conditions,
    read_pass,
    scores_path,
)
from devteam.storage.artifacts import ArtifactStore
from devteam.storage.db import connect, migrate, schema_version
from devteam.storage.event_log import Event, EventLog, event_hash

pytestmark = pytest.mark.usefixtures("run_process")

PARAMETERS = {"provider": "scripted", "model": "scripted-llm", "effort": "medium"}
TOKEN_CAP = 30_000
IMAGE = "devteam-sandbox:3@sha256:fake"
DEV = [11, 12, 13]  # 11 and 13 get correct code, 12 wrong code
SWEEP_ID = "sweep-20261221T150000Z-0000000a"
SECRET = "hidden-text-that-must-never-be-stored"


def hidden_record(task_id: int, split: int = 0) -> HiddenRecord:
    """A made-up record: two asserts and an MBPP+ script, each with the secret text.

    Every split gives a record a new marker; `split` stands for which split wrote it.
    """
    marker = f"devteam-marker-{(split << 64) + task_id:032x}"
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
    """Settings from the environment only, public and hidden records, a made-up dev list."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setitem(hidden_store.HiddenDataSettings.model_config, "env_file", None)
    for name in list(os.environ):
        if name.startswith("DEVTEAM_") or name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name)
    found = World(state=tmp_path / "var", public=tmp_path / "public", hidden=tmp_path / "hidden")
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(found.state))
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(found.public))
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(found.hidden))
    splits = tmp_path / "splits"
    for folder in (found.public, found.hidden, splits):
        folder.mkdir()
    monkeypatch.setattr(public, "SPLITS_DIR", splits)
    (splits / "dev.txt").write_text("".join(f"{task_id}\n" for task_id in DEV), "utf-8")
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


def write_sweep_file(world: World, name: str, model, sweep_id: str = SWEEP_ID) -> Path:
    """Write a sweep file as the sweep runner does: indented JSON, `\\n` line ends."""
    path = sweep_folder(world.state, sweep_id) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(model.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def manifest_of(sweep_id: str, task_ids: list[int], repetitions: int) -> SweepManifest:
    """A manifest of one variant over `task_ids`, repetition by repetition."""
    return SweepManifest(
        sweep_id=sweep_id,
        created_at="2026-12-21T15:00:00.000000+00:00",
        task_list="dev",
        task_ids=task_ids,
        variants=["single-oneshot"],
        repetitions=repetitions,
        seed=3,
        model="claude-haiku-5-5",
        effort="medium",
        token_cap=TOKEN_CAP,
        concurrency=1,
        max_sweep_usd="25",
        cost_bound_usd="0.09",
        entries=[
            ManifestEntry(task_id=task_id, variant="single-oneshot", repetition=repetition)
            for repetition in range(1, repetitions + 1)
            for task_id in task_ids
        ],
    )


def close_sweep(world: World, manifest: SweepManifest, runs: list[CountedRun]) -> None:
    """Write the closing record as the sweep runner does after the last run."""
    folder = sweep_folder(world.state, manifest.sweep_id)
    with closing(connect(database_path(Settings()))) as conn:
        head_seq, head_hash = EventLog(conn).head()
    closure = SweepClosure(
        sweep_id=manifest.sweep_id,
        manifest_sha256=hashlib.sha256((folder / MANIFEST_FILE).read_bytes()).hexdigest(),
        head_seq=head_seq,
        head_hash=head_hash,
        closed_at="2026-12-21T15:05:00.000000+00:00",
        runs=runs,
    )
    write_sweep_file(world, CLOSED_FILE, closure, manifest.sweep_id)


def make_sweep(
    world: World,
    sandbox: LoadingSandbox | None = None,
    *,
    close: bool = True,
    sweep_id: str = SWEEP_ID,
    start_again: bool = False,
) -> str:
    """Run a sweep over the dev list, one variant, two repetitions, and close it.

    The manifest is written first; the engine then runs its entries in order. If a run is
    interrupted, the sweep stops there and stays open, unless `start_again`: then the entry
    is started again once under the same key, as `devteam eval --resume` does after a fix.
    Returns the sweep id.
    """
    manifest = manifest_of(sweep_id, DEV, 2)
    write_sweep_file(world, MANIFEST_FILE, manifest, sweep_id)
    engine = make_engine(sandbox)
    runs = []
    for entry in manifest.entries:
        task = PublicTask.model_validate_json((world.public / f"{entry.task_id}.json").read_text())
        arguments = {"sweep_id": sweep_id, "variant": entry.variant, "repetition": entry.repetition}
        try:
            run_id = engine.run_in_sweep(task, **arguments)
        except RunInterruptedError:
            if not start_again:
                return sweep_id  # the sweep stops at the first failure and stays open
            run_id = engine.run_in_sweep(task, **arguments)
        runs.append(CountedRun(**entry.model_dump(), run_id=run_id))
    if close:
        close_sweep(world, manifest, runs)
    return sweep_id


def run_entry(world: World, engine: Engine, task_id: int, **arguments) -> str:
    """Run one entry of the manifest of `SWEEP_ID` as the sweep runner does: repetition 1.

    `arguments` go to `Engine.run_in_sweep`, for example `start=2` or another repetition.
    Returns the run id.
    """
    task = PublicTask.model_validate_json((world.public / f"{task_id}.json").read_text("utf-8"))
    arguments = {"sweep_id": SWEEP_ID, "variant": "single-oneshot", "repetition": 1} | arguments
    return engine.run_in_sweep(task, **arguments)


def hand_written_run(
    sweep_id: str,
    task_id: int,
    codes: list[str],
    numbers: list[int],
    variant: str = "single-oneshot",
) -> str:
    """Write a finished run of a sweep event by event, with one revision per code.

    The engine of v0.1 writes one revision per run and runs one variant; the loop of B-22
    writes several revisions and runs the others. This run stands in for one of those: its
    revisions carry `numbers`, the last one is final.
    """
    run_id = f"hand-written-{task_id}"
    ids = EventIds(
        project_id=sweep_id, task_id=str(task_id), attempt_id=f"a-{run_id}", run_id=run_id
    )
    with closing(connect(database_path(Settings()))) as conn:
        migrate(conn)
        log, store = EventLog(conn), ArtifactStore(conn)
        task_hash = store.put(f'{{"task": {task_id}}}')
        events = [
            TaskSubmitted(
                ids=ids,
                task_hash=task_hash,
                variant=variant,
                mode="benchmark",
                sweep_id=sweep_id,
                repetition=1,
            )
        ]
        for number, code in zip(numbers, codes, strict=True):
            code_hash = store.put(code, llm_call_id=f"call-{run_id}-{number}")
            events.append(
                RevisionCreated(
                    ids=ids,
                    revision=number,
                    code_hash=code_hash,
                    llm_call_id=f"call-{run_id}-{number}",
                    tokens_used=100 * number,
                )
            )
        events.append(RunReadyForReview(ids=ids, revision=numbers[-1]))
        for event in events:
            log.append(**event.log_arguments())
    return run_id


def score(sandbox: JudgingSandbox | None = None, **target) -> int:
    """Score a sweep or a run with the judging sandbox."""
    sandbox = sandbox or JudgingSandbox()
    return scorer.score_command(sandbox=sandbox, image_check=lambda: sandbox.image, **target)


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


def test_a_later_event_of_a_run_of_the_sweep_under_another_project_is_refused(
    world: World, capsys
) -> None:
    # A second revision is appended to a counted run after the sweep was closed, under a
    # project that is not the sweep. The engine cannot write this, but the hash chain
    # accepts it, and it would be scored although the recorded head does not cover it.
    sweep_id = make_sweep(world)
    counted = load_closure(world.state, sweep_id).runs[0]
    with closing(connect(database_path(Settings()))) as conn:
        log, store = EventLog(conn), ArtifactStore(conn)
        code_hash = store.put("def f():\n    return 'CORRECT'\n", llm_call_id="call-late")
        log.append(
            RevisionCreated.event_type,
            {"revision": 2, "code_hash": code_hash, "llm_call_id": "call-late", "tokens_used": 1},
            project_id="benchmark",
            task_id=str(counted.task_id),
            attempt_id="a-late",
            run_id=counted.run_id,
        )
    sandbox = JudgingSandbox()

    exit_code = score(sandbox, sweep=sweep_id)

    assert exit_code == 1
    assert f"sweep {sweep_id} has events after it was closed" in capsys.readouterr().err
    assert sandbox.calls == []
    assert not scores_path(Settings()).exists()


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
    assert "Same conditions and results as pass 1." in capsys.readouterr().out


def test_a_difference_between_two_passes_is_printed(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    capsys.readouterr()

    exit_code = score(JudgingSandbox(flip=True), sweep=sweep_id)

    out = capsys.readouterr().out
    assert exit_code == scorer.EXIT_DIFFERS
    assert "12 difference(s) from pass 1:" in out
    assert "passed: True -> False" in out and "passed: False -> True" in out


def test_a_difference_has_another_exit_code_than_a_wrong_command_line(capsys) -> None:
    from devteam import cli

    with pytest.raises(SystemExit) as stopped:
        cli.main(["score"])  # neither --sweep nor --run: argparse stops with its own code

    assert stopped.value.code == 2
    assert scorer.EXIT_DIFFERS == 3
    assert "one of the arguments --sweep --run is required" in capsys.readouterr().err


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


def test_a_report_from_another_image_stops_the_pass(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    sandbox = JudgingSandbox(image="devteam-sandbox:3@sha256:other")

    exit_code = scorer.score_command(sweep=sweep_id, sandbox=sandbox, image_check=lambda: IMAGE)

    with closing(scores_db()) as conn:
        complete = finished_passes(conn, "sweep", sweep_id)
    assert exit_code == 1
    assert "the sandbox image changed during the pass" in capsys.readouterr().err
    assert complete == []


def test_another_image_for_a_later_revision_stops_the_pass(world: World, capsys) -> None:
    # Two executions per revision, so calls 3 and 4 are the second one. It is neither the
    # first nor the last revision: every revision must be compared.
    sweep_id = make_sweep(world)

    class OtherImageOnce(JudgingSandbox):
        def execute(
            self, code: str, tests: Sequence[TestCase], limits: SandboxLimits
        ) -> ExecutionReport:
            report = super().execute(code, tests, limits)
            if len(self.calls) in (3, 4):
                return report.model_copy(update={"image": "devteam-sandbox:3@sha256:other"})
            return report

    exit_code = score(OtherImageOnce(), sweep=sweep_id)

    with closing(scores_db()) as conn:
        complete = finished_passes(conn, "sweep", sweep_id)
    assert exit_code == 1
    assert f"{IMAGE} became devteam-sandbox:3@sha256:other" in capsys.readouterr().err
    assert complete == []


def test_the_sandbox_that_scores_is_asked_for_its_image_once_before_it_runs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `DockerSandbox.image_ref` pins the image of the sandbox it is called on, so asking another
    # sandbox could record another image than the one that runs. It is asked first, so that a
    # stopped Docker or a missing image is refused before a pass starts.
    sweep_id = make_sweep(world)
    made = []

    class PinningSandbox(JudgingSandbox):
        def __init__(self) -> None:
            super().__init__()
            self.executions_when_asked: list[int] = []
            made.append(self)

        def image_ref(self) -> str:
            self.executions_when_asked.append(len(self.calls))
            return self.image

    monkeypatch.setattr(scorer, "DockerSandbox", PinningSandbox)

    exit_code = scorer.score_command(sweep=sweep_id)

    assert exit_code == 0
    assert len(made) == 1
    assert made[0].executions_when_asked == [0]
    assert made[0].calls  # the same sandbox ran the code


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


# --- Review of #90: which runs and revisions are scored ---


def test_only_the_runs_of_the_scored_sweep_are_scored(world: World) -> None:
    other = "sweep-20261221T150000Z-0000000b"
    sweep_id = make_sweep(world)
    make_sweep(world, sweep_id=other)  # a second sweep in the same database
    task = PublicTask.model_validate_json((world.public / "11.json").read_text("utf-8"))
    outside = make_engine().run_public_task(task)  # and a run outside any sweep

    score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        rows = read_pass(conn, 1)
    closure = load_closure(world.state, sweep_id)
    scored = {row.revision.run_id for row in rows}
    assert scored == {run.run_id for run in closure.runs}
    assert outside not in scored
    assert not scored & {run.run_id for run in load_closure(world.state, other).runs}


def sweep_with_runs_outside_its_manifest(world: World) -> tuple[list[str], list[str]]:
    """Close `SWEEP_ID` over tasks 11 and 12 with three more runs that name it.

    Returns the ids of the runs of the manifest and of the three others: one on a task,
    one of a repetition and one of a variant that the manifest does not list.
    """
    manifest = manifest_of(SWEEP_ID, [11, 12], 1)
    write_sweep_file(world, MANIFEST_FILE, manifest)
    engine = make_engine()
    counted = [
        CountedRun(**entry.model_dump(), run_id=run_entry(world, engine, entry.task_id))
        for entry in manifest.entries
    ]
    others = [
        run_entry(world, engine, 13),
        run_entry(world, engine, 11, repetition=2),
        hand_written_run(SWEEP_ID, 12, ["def f():\n    return 'CORRECT'\n"], [1], variant="team"),
    ]
    close_sweep(world, manifest, counted)
    return [run.run_id for run in counted], others


def test_a_run_of_the_sweep_outside_its_manifest_is_not_scored(world: World, capsys) -> None:
    official, _ = sweep_with_runs_outside_its_manifest(world)

    exit_code = score(sweep=SWEEP_ID)

    with closing(scores_db()) as conn:
        rows = read_pass(conn, 1)
    assert exit_code == 0
    assert {row.revision.run_id for row in rows} == set(official)
    assert "3 run(s) of the sweep are for no entry of its manifest" in capsys.readouterr().out


def test_a_run_outside_the_manifest_of_its_sweep_is_refused(world: World, capsys) -> None:
    # Task 13 is a dev task here, but a run could name a closed sweep to get around the
    # rule that outside a sweep only dev tasks are scored.
    official, others = sweep_with_runs_outside_its_manifest(world)

    exit_codes = [score(run=run_id) for run_id in others]

    assert exit_codes == [1, 1, 1]
    assert capsys.readouterr().err.count("it is for no entry of its manifest") == 3
    assert not scores_path(Settings()).exists()
    assert score(run=official[0]) == 0


def test_every_revision_of_a_run_is_scored(world: World) -> None:
    manifest = manifest_of(SWEEP_ID, [11], 1)
    write_sweep_file(world, MANIFEST_FILE, manifest)
    codes = ["def f():\n    return 'WRONG'\n", "def f():\n    return 'CORRECT'\n"]
    run_id = hand_written_run(SWEEP_ID, 11, codes, [1, 2])
    close_sweep(
        world,
        manifest,
        [CountedRun(task_id=11, variant="single-oneshot", repetition=1, run_id=run_id)],
    )

    exit_code = score(sweep=SWEEP_ID)

    with closing(scores_db()) as conn:
        rows = read_pass(conn, 1)
    assert exit_code == 0
    assert [(row.revision.revision, row.suite, row.passed) for row in rows] == [
        (1, "asserts", False),
        (1, "plus", False),
        (2, "asserts", True),
        (2, "plus", True),
    ]


def test_an_interrupted_run_of_a_closed_sweep_is_scored_too(world: World) -> None:
    # The load check of the second run fails after its revision is saved; the entry is
    # started again under the same key, as a resumed sweep does, and that run counts.
    sweep_id = make_sweep(world, LoadingSandbox(fail_calls=[2]), start_again=True)

    score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        rows = read_pass(conn, 1)
    counted = {run.run_id for run in load_closure(world.state, sweep_id).runs}
    scored = {row.revision.run_id for row in rows}
    assert len(scored) == 7  # the six counted runs and the interrupted one
    assert len(scored - counted) == 1


def test_two_revisions_with_one_number_are_refused_before_a_pass_starts(
    world: World, capsys
) -> None:
    manifest = manifest_of(SWEEP_ID, [11], 1)
    write_sweep_file(world, MANIFEST_FILE, manifest)
    run_id = hand_written_run(SWEEP_ID, 11, ["def f():\n    pass\n"] * 2, [1, 1])
    close_sweep(
        world,
        manifest,
        [CountedRun(task_id=11, variant="single-oneshot", repetition=1, run_id=run_id)],
    )

    exit_code = score(sweep=SWEEP_ID)

    assert exit_code == 1
    assert f"run {run_id} has two revisions 1" in capsys.readouterr().err
    assert not scores_path(Settings()).exists()


# --- Review of #90: the counted runs of the closing record ---


def forge_counted_runs(world: World, change) -> None:
    """Rewrite the counted runs of the closing record of `SWEEP_ID`."""
    closure = load_closure(world.state, SWEEP_ID)
    runs = change(closure.model_dump()["runs"])
    write_sweep_file(world, CLOSED_FILE, SweepClosure(**(closure.model_dump() | {"runs": runs})))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda runs: [runs[0] | {"run_id": "no-such-run"}, *runs[1:]],
            "the sweep has no such run",
        ),
        (
            lambda runs: [run | {"run_id": runs[0]["run_id"]} for run in runs],
            "for two entries",
        ),
        (
            lambda runs: [
                runs[1] | {"task_id": runs[0]["task_id"]},
                runs[0] | {"task_id": runs[1]["task_id"]},
                *runs[2:],
            ],
            "but that run is for task",
        ),
    ],
)
def test_a_closing_record_that_the_event_log_does_not_bear_out_is_refused(
    world: World, change, message: str, capsys
) -> None:
    make_sweep(world)
    forge_counted_runs(world, change)

    exit_code = score(sweep=SWEEP_ID)

    assert exit_code == 1
    assert message in capsys.readouterr().err
    assert not scores_path(Settings()).exists()


def test_a_counted_run_without_a_final_event_is_refused(world: World, capsys) -> None:
    make_sweep(world, LoadingSandbox(fail_calls=[2]), start_again=True)
    interrupted = next(
        run_id
        for run_id in {event.run_id for event in _events() if event.run_id}
        if run_id not in {run.run_id for run in load_closure(world.state, SWEEP_ID).runs}
    )
    forge_counted_runs(world, lambda runs: [runs[0], runs[1] | {"run_id": interrupted}, *runs[2:]])

    exit_code = score(sweep=SWEEP_ID)

    assert exit_code == 1
    assert "has no final event before the head" in capsys.readouterr().err


def test_the_counted_run_must_have_the_highest_start_number() -> None:
    # A voided run starts again with the next start number (#91): the run that counts is the
    # final run of the highest start. The rule itself; the next two tests go through the engine.
    entry = (11, "single-oneshot", 1)
    runs = {
        "first": scorer.SweepRun(key=entry, start=1, final=True),
        "again": scorer.SweepRun(key=entry, start=2, final=True),
    }
    counted = CountedRun(task_id=11, variant="single-oneshot", repetition=1, run_id="first")
    closure = SweepClosure(
        sweep_id=SWEEP_ID,
        manifest_sha256="a" * 64,
        head_seq=1,
        head_hash="b" * 64,
        closed_at="2026-12-21T15:05:00.000000+00:00",
        runs=[counted],
    )

    with pytest.raises(
        scorer.ScoringRefusedError, match="it is start 1 and the entry has a start 2"
    ):
        scorer._check_counted_runs(closure, runs)
    scorer._check_counted_runs(
        closure.model_copy(update={"runs": [counted.model_copy(update={"run_id": "again"})]}), runs
    )


def test_a_run_started_again_counts_instead_of_the_voided_run(world: World, capsys) -> None:
    # The engine stores the start number in `task_submitted` from the second start on (#91).
    manifest = manifest_of(SWEEP_ID, [11], 1)
    write_sweep_file(world, MANIFEST_FILE, manifest)
    engine = make_engine()
    voided = run_entry(world, engine, 11)
    again = run_entry(world, engine, 11, start=2)
    counted = CountedRun(task_id=11, variant="single-oneshot", repetition=1, run_id=voided)
    close_sweep(world, manifest, [counted])

    refused = score(sweep=SWEEP_ID)

    assert refused == 1
    assert "it is start 1 and the entry has a start 2" in capsys.readouterr().err
    close_sweep(world, manifest, [counted.model_copy(update={"run_id": again})])
    assert score(sweep=SWEEP_ID) == 0
    with closing(scores_db()) as conn:
        scored = {row.revision.run_id for row in read_pass(conn, 1)}
    assert scored == {voided, again}  # the voided run stays in the sweep and is scored too


def test_a_final_run_does_not_count_when_a_later_start_is_interrupted(world: World, capsys) -> None:
    # The highest start number of an entry is taken over all its runs, final or not: a start
    # 2 that never finished leaves the entry without a run that counts.
    manifest = manifest_of(SWEEP_ID, [11], 1)
    write_sweep_file(world, MANIFEST_FILE, manifest)
    engine = make_engine(LoadingSandbox(fail_calls=[2]))
    first = run_entry(world, engine, 11)
    with pytest.raises(RunInterruptedError):
        run_entry(world, engine, 11, start=2)
    close_sweep(
        world,
        manifest,
        [CountedRun(task_id=11, variant="single-oneshot", repetition=1, run_id=first)],
    )

    exit_code = score(sweep=SWEEP_ID)

    assert exit_code == 1
    assert "it is start 1 and the entry has a start 2" in capsys.readouterr().err
    assert not scores_path(Settings()).exists()


def test_a_closing_record_of_another_sweep_is_refused(world: World, capsys) -> None:
    make_sweep(world)
    closure = load_closure(world.state, SWEEP_ID)
    other = closure.model_copy(update={"sweep_id": "sweep-20261221T150000Z-0000000b"})
    write_sweep_file(world, CLOSED_FILE, other)

    exit_code = score(sweep=SWEEP_ID)

    assert exit_code == 1
    assert "is of another sweep" in capsys.readouterr().err


def test_a_pass_records_the_hashes_of_the_files_that_closed_the_sweep(world: World) -> None:
    sweep_id = make_sweep(world)
    folder = sweep_folder(world.state, sweep_id)

    score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        conditions = read_conditions(conn, 1)
    closure = load_closure(world.state, sweep_id)
    assert (
        conditions.manifest_sha256
        == hashlib.sha256((folder / MANIFEST_FILE).read_bytes()).hexdigest()
    )
    assert (
        conditions.closure_sha256 == hashlib.sha256((folder / CLOSED_FILE).read_bytes()).hexdigest()
    )
    assert (conditions.head_seq, conditions.head_hash) == (closure.head_seq, closure.head_hash)
    assert (conditions.image, conditions.scoring_timeout_s) == (IMAGE, 60)


@pytest.mark.parametrize("target", ["sweep", "run"])
def test_each_sweep_file_is_read_once_and_hashed_as_it_was_read(
    world: World, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    # One read per file: with a read to check a file and another to hash it, the recorded
    # hash could be of other bytes than the ones that were checked.
    sweep_id = make_sweep(world)
    run_id = load_closure(world.state, sweep_id).runs[0].run_id
    folder = sweep_folder(world.state, sweep_id)
    hashes = {
        name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
        for name in (MANIFEST_FILE, CLOSED_FILE)
    }
    open_file, opened = Path.open, []

    def counting_open(path: Path, *arguments, **options):
        # `Path.read_bytes` and `Path.read_text` both open the file through `Path.open`.
        if path.parent == folder:
            opened.append(path.name)
        return open_file(path, *arguments, **options)

    monkeypatch.setattr(Path, "open", counting_open)

    exit_code = score(sweep=sweep_id) if target == "sweep" else score(run=run_id)

    with closing(scores_db()) as conn:
        conditions = read_conditions(conn, 1)
    assert exit_code == 0
    assert sorted(opened) == sorted(hashes)
    assert conditions.manifest_sha256 == hashes[MANIFEST_FILE]
    assert conditions.closure_sha256 == hashes[CLOSED_FILE]


# --- Review of #90: comparing passes ---


def test_a_pass_on_other_hidden_records_is_reported_as_different(world: World, capsys) -> None:
    # `devteam data split --force` between two passes writes every hidden record again with
    # a new marker. Here one record of the sweep is replaced that way; the tests are the same.
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    (world.hidden / "12.json").write_text(hidden_record(12, split=1).model_dump_json(), "utf-8")
    capsys.readouterr()

    exit_code = score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        before, after = (read_conditions(conn, pass_id).hidden_sha256 for pass_id in (1, 2))
        assert read_pass(conn, 1) == read_pass(conn, 2)
    out = capsys.readouterr().out
    assert exit_code == scorer.EXIT_DIFFERS
    assert before != after
    assert "1 difference(s) from pass 1:" in out
    assert f"pass condition hidden_sha256: {before} -> {after}" in out


def test_a_pass_records_every_limit_that_the_sandbox_was_given(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    sweep_id = make_sweep(world)
    monkeypatch.setenv("DEVTEAM_SANDBOX_MEMORY_MB", "32")
    monkeypatch.setenv("DEVTEAM_SANDBOX_PIDS", "4")
    sandbox = JudgingSandbox()

    score(sandbox, sweep=sweep_id)

    with closing(scores_db()) as conn:
        conditions = read_conditions(conn, 1)
    (limits,) = {limits for _, _, limits in sandbox.calls}
    # Every field of `SandboxLimits`: a new limit must get a column before this passes.
    assert dataclasses.asdict(limits) == {
        "timeout_s": conditions.scoring_timeout_s,
        "memory_mb": conditions.sandbox_memory_mb,
        "cpus": conditions.sandbox_cpus,
        "pids": conditions.sandbox_pids,
        "scratch_mb": conditions.sandbox_scratch_mb,
        "output_mb": conditions.sandbox_output_mb,
    }
    assert (limits.timeout_s, limits.memory_mb, limits.pids) == (60, 32, 4)


@pytest.mark.parametrize(
    ("setting", "value", "difference"),
    [
        ("SCORING_TIMEOUT_S", "7", "scoring_timeout_s: 60.0 -> 7.0"),
        ("SANDBOX_MEMORY_MB", "32", "sandbox_memory_mb: 256 -> 32"),
        ("SANDBOX_CPUS", "0.5", "sandbox_cpus: 1.0 -> 0.5"),
        ("SANDBOX_PIDS", "4", "sandbox_pids: 64 -> 4"),
        ("SANDBOX_SCRATCH_MB", "8", "sandbox_scratch_mb: 16 -> 8"),
        ("SANDBOX_OUTPUT_MB", "2", "sandbox_output_mb: 1 -> 2"),
    ],
)
def test_a_pass_under_another_sandbox_limit_is_reported_as_different(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys, setting: str, value: str, difference: str
) -> None:
    # The limits are frozen at the tag (protocol, section 10): two passes of a sweep under
    # different limits are not the same measurement twice.
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    monkeypatch.setenv(f"DEVTEAM_{setting}", value)
    capsys.readouterr()

    exit_code = score(sweep=sweep_id)

    out = capsys.readouterr().out
    assert exit_code == scorer.EXIT_DIFFERS
    assert "1 difference(s) from pass 1:" in out
    assert f"pass condition {difference}" in out


def test_passes_under_other_conditions_are_reported_as_different(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    monkeypatch.setenv("DEVTEAM_SCORING_TIMEOUT_S", "7")
    capsys.readouterr()

    exit_code = score(JudgingSandbox(image="devteam-sandbox:3@sha256:other"), sweep=sweep_id)

    out = capsys.readouterr().out
    assert exit_code == scorer.EXIT_DIFFERS
    assert "pass condition scoring_timeout_s: 60.0 -> 7.0" in out
    assert f"pass condition image: {IMAGE} -> devteam-sandbox:3@sha256:other" in out
    assert "Same" not in out


def test_other_outcomes_with_the_same_verdict_are_a_difference(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    capsys.readouterr()

    class Erroring(JudgingSandbox):
        def execute(self, code, tests, limits):
            report = super().execute(code, tests, limits)
            results = [
                result.model_copy(update={"outcome": "error"})
                if result.outcome == "fail"
                else result
                for result in report.results
            ]
            return report.model_copy(update={"results": results})

    exit_code = score(Erroring(), sweep=sweep_id)

    out = capsys.readouterr().out
    assert exit_code == scorer.EXIT_DIFFERS
    assert "outcomes: ['fail', 'fail'] -> ['error', 'error']" in out
    assert "passed:" not in out


def test_a_pass_is_compared_with_the_previous_complete_pass_of_the_same_sweep(
    world: World, capsys
) -> None:
    sweep_id = make_sweep(world)
    other = make_sweep(world, sweep_id="sweep-20261221T150000Z-0000000b")
    score(sweep=sweep_id)  # pass 1
    score(JudgingSandbox(flip=True), sweep=sweep_id)  # pass 2: differs from pass 1
    score(sweep=other)  # pass 3: another sweep
    score(JudgingSandbox(fail_at=1), sweep=sweep_id)  # pass 4: stopped, never complete
    capsys.readouterr()

    exit_code = score(JudgingSandbox(flip=True), sweep=sweep_id)  # pass 5: as pass 2

    assert exit_code == 0
    assert "Same conditions and results as pass 2." in capsys.readouterr().out


# --- Review of #90: a run outside a sweep ---


def test_a_run_outside_a_sweep_must_be_about_a_dev_task(world: World, capsys) -> None:
    task = PublicTask.model_validate_json((world.public / "12.json").read_text("utf-8"))
    run_id = make_engine().run_public_task(task)
    public.SPLITS_DIR.joinpath("dev.txt").write_text("11\n13\n", "utf-8")

    exit_code = score(run=run_id)

    assert exit_code == 1
    assert "which is not in splits/dev.txt" in capsys.readouterr().err


def test_a_run_outside_a_sweep_is_refused_without_the_dev_list(world: World, capsys) -> None:
    task = PublicTask.model_validate_json((world.public / "11.json").read_text("utf-8"))
    run_id = make_engine().run_public_task(task)
    public.SPLITS_DIR.joinpath("dev.txt").unlink()

    exit_code = score(run=run_id)

    assert exit_code == 1
    assert "cannot check the task against splits/dev.txt" in capsys.readouterr().err


def test_a_run_outside_a_sweep_in_a_broken_event_log_is_refused(world: World, capsys) -> None:
    task = PublicTask.model_validate_json((world.public / "11.json").read_text("utf-8"))
    run_id = make_engine().run_public_task(task)
    with closing(connect(database_path(Settings()))) as conn:  # an edit outside the app
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET created_at = 'edited' WHERE seq = 1")

    exit_code = score(run=run_id)

    assert exit_code == 1
    assert "the event log fails its hash check at event 1" in capsys.readouterr().err


# --- Review of #90: refusals instead of tracebacks ---


def test_a_sweep_file_that_cannot_be_read_is_refused(world: World, capsys) -> None:
    make_sweep(world)
    closed = sweep_folder(world.state, SWEEP_ID) / CLOSED_FILE
    closed.unlink()
    closed.mkdir()  # a folder where the file should be

    exit_code = score(sweep=SWEEP_ID)

    assert exit_code == 1
    assert "closed.json" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    [
        f'{{"{SECRET}": 1}}',
        f'{{"sweep_id": "x", "runs": [{{"{SECRET}": 1}}]}}',
    ],
)
def test_an_unknown_key_of_a_sweep_file_is_not_quoted(world: World, text: str, capsys) -> None:
    make_sweep(world)
    (sweep_folder(world.state, SWEEP_ID) / CLOSED_FILE).write_text(text, "utf-8")

    exit_code = score(sweep=SWEEP_ID)

    message = capsys.readouterr().err
    assert exit_code == 1
    assert "(unknown field)" in message
    assert SECRET not in message


def test_a_run_time_database_that_is_no_database_is_refused(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    database = database_path(Settings())
    for leftover in database.parent.glob(f"{database.name}-*"):
        leftover.unlink()
    database.write_bytes(b"this is not an SQLite file\n" * 200)

    exit_codes = [score(sweep=sweep_id), score(run="any-run")]

    message = capsys.readouterr().err
    assert exit_codes == [1, 1]
    assert message.count("cannot be read as the run-time database") == 2
    assert not scores_path(Settings()).exists()


@pytest.mark.parametrize("payload", ["{}", "no JSON at all"])
@pytest.mark.parametrize("target", ["a run outside a sweep", "a run of a sweep", "a sweep"])
def test_a_changed_first_event_is_refused_by_the_hash_check(
    world: World, capsys, target: str, payload: str
) -> None:
    # The hash check comes before the events are read, so a changed `task_submitted` is a
    # refusal that names the event, also when its payload cannot even be parsed any more.
    if target == "a run outside a sweep":
        task = PublicTask.model_validate_json((world.public / "11.json").read_text("utf-8"))
        run_id = make_engine().run_public_task(task)
    else:
        run_id = load_closure(world.state, make_sweep(world)).runs[0].run_id
    with closing(connect(database_path(Settings()))) as conn:  # an edit outside the app
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("PRAGMA ignore_check_constraints = ON")  # the payload must be JSON
        conn.execute(
            "UPDATE events SET payload = ? WHERE run_id = ? AND event_type = ?",
            (payload, run_id, TaskSubmitted.event_type),
        )

    exit_code = score(sweep=SWEEP_ID) if target == "a sweep" else score(run=run_id)

    assert exit_code == 1
    assert "the event log fails its hash check at event 1" in capsys.readouterr().err
    assert not scores_path(Settings()).exists()


def append_event(event_type: str, payload: dict, run_id: str, task_id: str = "11") -> None:
    """Append an event with a valid hash to the event log, whatever its content.

    The engine validates every event before it writes it. This stands for anything else
    that writes to the database.
    """
    database = database_path(Settings())
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(database)) as conn:
        migrate(conn)
        EventLog(conn).append(
            event_type,
            payload,
            project_id="benchmark",
            task_id=task_id,
            attempt_id=f"a-{run_id}",
            run_id=run_id,
        )


A_START = {"task_hash": "a" * 64, "variant": "single-oneshot", "mode": "benchmark"}
NO_START = {"variant": SECRET}  # stands for text of an event that must not be quoted


@pytest.mark.parametrize(
    "place",
    ["the start of the run", "a revision of the run", "the start of another run", "a sweep"],
)
def test_an_event_that_does_not_fit_its_type_is_refused(world: World, capsys, place: str) -> None:
    # The chain holds, but an event is not what its type says. Wherever the scorer reads
    # it, that is a refusal that gives the number of the event and quotes nothing of it.
    if place == "the start of the run":
        append_event(TaskSubmitted.event_type, NO_START, "the-run")
        odd = 1
    elif place == "a revision of the run":
        append_event(TaskSubmitted.event_type, A_START, "the-run")
        append_event(RevisionCreated.event_type, {"revision": SECRET}, "the-run")
        append_event(RunReadyForReview.event_type, {"revision": 1}, "the-run")
        odd = 2
    elif place == "the start of another run":
        append_event(TaskSubmitted.event_type, A_START, "the-run")
        append_event(RunReadyForReview.event_type, {"revision": 1}, "the-run")
        append_event(TaskSubmitted.event_type, NO_START, "another-run")
        odd = 3
    else:
        append_event(TaskSubmitted.event_type, NO_START, "another-run")
        make_sweep(world)
        odd = 1

    exit_code = score(sweep=SWEEP_ID) if place == "a sweep" else score(run="the-run")

    message = capsys.readouterr().err
    assert exit_code == 1
    assert f"event {odd} of the event log does not fit its type" in message
    assert SECRET not in message
    assert not scores_path(Settings()).exists()


def test_an_event_whose_payload_is_no_object_is_refused() -> None:
    # `EventLog.append` takes objects only, so this event is built here as it would be read.
    event = Event(
        seq=7,
        event_type=TaskSubmitted.event_type,
        payload=[SECRET],
        created_at="2026-12-22T10:00:00.000000+00:00",
        project_id="benchmark",
        task_id="11",
        attempt_id="a-1",
        parent_attempt_id=None,
        run_id="the-run",
        retry_from_seq=None,
        prev_hash="a" * 64,
        hash="b" * 64,
    )

    with pytest.raises(scorer.ScoringRefusedError) as refused:
        scorer._read(event)

    assert str(refused.value).startswith("event 7 of the event log does not fit its type")
    assert SECRET not in str(refused.value)


@pytest.mark.parametrize(
    "payload",
    ["no JSON at all", '{"revision":' + "9" * 5000 + "}", "[" * 20_000 + "]" * 20_000],
)
def test_an_event_whose_payload_cannot_be_parsed_is_refused(
    world: World, capsys, payload: str
) -> None:
    # Stored with a valid hash, so the hash check passes, but Python cannot parse the
    # payload: no JSON, a number longer than `int` reads from text, or nested too deep.
    append_event(TaskSubmitted.event_type, A_START, "the-run")
    with closing(connect(database_path(Settings()))) as conn:  # an edit outside the app
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("PRAGMA ignore_check_constraints = ON")  # the payload must be JSON
        row = dict(conn.execute("SELECT * FROM events WHERE seq = 1").fetchone())
        new_hash = event_hash(row | {"payload": payload})
        conn.execute("UPDATE events SET payload = ?, hash = ? WHERE seq = 1", (payload, new_hash))

    exit_code = score(run="the-run")

    message = capsys.readouterr().err
    assert exit_code == 1
    if payload.startswith("["):
        # How deep `json` reads depends on the Python version: where it reads this payload,
        # the event is refused as one that does not fit its type.
        assert "payload that cannot be read" in message or "does not fit its type" in message
    else:
        assert "an event of the event log has a payload that cannot be read" in message
    assert payload[:11] not in message
    assert not scores_path(Settings()).exists()


@pytest.mark.parametrize("target", ["sweep", "run"])
def test_the_event_log_is_read_once_and_checked_as_it_was_read(
    world: World, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    # A check and a reading that are two reads of the database could disagree: an edit in
    # between would be scored unseen. The scorer makes one read that does both, and looks
    # nothing up in the event log a second time.
    sweep_id = make_sweep(world)
    run_id = load_closure(world.state, sweep_id).runs[0].run_id
    read_verified, reads = EventLog.read_verified, []

    def counting_read(log: EventLog):
        reads.append(1)
        return read_verified(log)

    def second_read(*arguments, **options):
        raise AssertionError("the scorer read the event log a second time")

    with monkeypatch.context() as patch:
        patch.setattr(EventLog, "read_verified", counting_read)
        for name in ("verify", "read_all", "read_run", "head"):
            patch.setattr(EventLog, name, second_read)
        exit_code = score(sweep=sweep_id) if target == "sweep" else score(run=run_id)

    assert exit_code == 0
    assert reads == [1]


def test_an_empty_event_log_holds_no_run(world: World, capsys) -> None:
    # A database with its tables and no event yet: the check of the log passes on nothing.
    database = database_path(Settings())
    database.parent.mkdir(parents=True)
    with closing(connect(database)) as conn:
        migrate(conn)

    exit_code = score(run="any-run")

    assert exit_code == 1
    assert "there is no run 'any-run' in the event log" in capsys.readouterr().err


def test_a_recorded_head_beyond_the_log_is_refused(world: World, capsys) -> None:
    # The closing record names an event that the log, as it was read, does not have: its
    # end was removed, or the sweep was closed again while the command was reading.
    sweep_id = make_sweep(world)
    closure = load_closure(world.state, sweep_id)
    beyond = closure.model_copy(update={"head_seq": closure.head_seq + 5})
    write_sweep_file(world, CLOSED_FILE, beyond, sweep_id)

    exit_code = score(sweep=sweep_id)

    message = capsys.readouterr().err
    assert exit_code == 1
    assert "does not hold the head recorded" in message
    assert "score again" in message
    assert not scores_path(Settings()).exists()


@pytest.mark.parametrize("task_id", ["²", "9" * 5000])
def test_a_run_whose_task_is_no_number_is_refused(world: World, capsys, task_id: str) -> None:
    # "²" is a digit for `str.isdigit` and no number for `int`, and `int` does not read
    # thousands of digits. The engine writes the ID of a benchmark task as a few ASCII
    # digits; anything else is not a benchmark task.
    append_event(TaskSubmitted.event_type, A_START, "the-run", task_id=task_id)
    append_event(RunReadyForReview.event_type, {"revision": 1}, "the-run", task_id=task_id)

    exit_code = score(run="the-run")

    assert exit_code == 1
    assert "run the-run is not about a benchmark task" in capsys.readouterr().err
    assert not scores_path(Settings()).exists()


# --- Review of #90: the scores database and the run-time database ---


def test_no_row_of_the_scores_database_can_be_replaced(world: World) -> None:
    sweep_id = make_sweep(world)
    score(JudgingSandbox(fail_at=3), sweep=sweep_id)  # pass 1 stops with the rows of revision 1
    score(sweep=sweep_id)  # pass 2 is complete

    with closing(scores_db()) as conn:
        row = conn.execute("SELECT * FROM suite_scores WHERE pass_id = 1 LIMIT 1").fetchone()
        columns = ", ".join(row.keys())
        marks = ", ".join("?" for _ in row.keys())
        for statement, values in (
            (f"INSERT OR REPLACE INTO suite_scores ({columns}) VALUES ({marks})", tuple(row)),
            ("INSERT OR REPLACE INTO finished_passes VALUES (2, 0, 'now')", ()),
            ("INSERT OR REPLACE INTO passes SELECT * FROM passes WHERE pass_id = 1", ()),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(statement, values)


def test_a_stop_after_the_pass_is_complete_says_that_it_counts(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    # Ctrl-C while the complete pass is compared with the one before: it has its
    # `finished_passes` row, so the message must not say that it does not count.
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)

    def stopped(*arguments) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(scorer, "compare_passes", stopped)

    exit_code = score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        assert finished_passes(conn, "sweep", sweep_id) == [1, 2]
    message = capsys.readouterr().err
    assert exit_code == scorer.EXIT_STOPPED_BY_USER
    assert "Pass 2 is complete and counts; it may not have been compared with pass 1" in message
    assert "does not count" not in message


def test_a_stop_right_after_the_pass_is_finished_says_that_it_counts(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    # Ctrl-C between the write of the `finished_passes` row and anything after it: the
    # scorer asks the database whether the pass is finished.
    sweep_id = make_sweep(world)
    finish_pass = scorer.finish_pass

    def finish_then_stop(*arguments) -> None:
        finish_pass(*arguments)
        raise KeyboardInterrupt

    monkeypatch.setattr(scorer, "finish_pass", finish_then_stop)

    exit_code = score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        assert finished_passes(conn, "sweep", sweep_id) == [1]
    message = capsys.readouterr().err
    assert exit_code == scorer.EXIT_STOPPED_BY_USER
    assert message.strip() == "devteam score: stopped. Pass 1 is complete and counts"


def test_a_stop_before_the_finished_row_is_committed_says_that_it_does_not_count(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    # Ctrl-C after the `finished_passes` row is written and before its transaction is
    # committed: the scorer's own connection sees the row, but it is rolled back.
    sweep_id = make_sweep(world)

    def stop_before_the_commit(conn: sqlite3.Connection, pass_id: int, scored: int) -> None:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO finished_passes VALUES (?, ?, 'now')", (pass_id, scored))
        raise KeyboardInterrupt

    monkeypatch.setattr(scorer, "finish_pass", stop_before_the_commit)

    exit_code = score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        assert finished_passes(conn, "sweep", sweep_id) == []
    assert exit_code == scorer.EXIT_STOPPED_BY_USER
    assert "The pass is not complete and does not count" in capsys.readouterr().err


def test_a_stop_during_the_pass_says_that_it_does_not_count(world: World, capsys) -> None:
    sweep_id = make_sweep(world)

    class StoppedAtTheThirdExecution(JudgingSandbox):
        def execute(self, code, tests, limits):
            if len(self.calls) == 2:
                raise KeyboardInterrupt
            return super().execute(code, tests, limits)

    exit_code = score(StoppedAtTheThirdExecution(), sweep=sweep_id)

    with closing(scores_db()) as conn:
        assert finished_passes(conn, "sweep", sweep_id) == []
    assert exit_code == scorer.EXIT_STOPPED_BY_USER
    assert "The pass is not complete and does not count" in capsys.readouterr().err
    assert not (world.state / scorer.LOCK_FILE).exists()


def draft_scores_database(path: Path) -> None:
    """Make a scores database of this schema version whose `passes` table lacks a column."""
    schema = "\n".join(
        line for line in scores_database.SCHEMA.splitlines() if "hidden_sha256" not in line
    )
    with closing(sqlite3.connect(path, autocommit=True)) as conn:
        conn.executescript(schema)
        conn.execute(f"PRAGMA user_version = {scores_database.SCHEMA_VERSION:d}")


@pytest.mark.parametrize("kind", ["not a database", "other columns"])
def test_a_scores_database_that_cannot_be_used_is_refused(world: World, capsys, kind: str) -> None:
    sweep_id = make_sweep(world)
    path = scores_path(Settings())
    if kind == "not a database":
        path.write_bytes(b"this is not an SQLite file\n" * 200)
    else:
        draft_scores_database(path)
    before = path.read_bytes()
    sandbox = JudgingSandbox()

    exit_code = score(sandbox, sweep=sweep_id)

    assert exit_code == 1
    assert f"the scores database {path} cannot be used" in capsys.readouterr().err
    assert sandbox.calls == []
    assert path.read_bytes() == before  # no pass was started
    assert not (world.state / scorer.LOCK_FILE).exists()


def test_a_scores_database_that_fails_during_a_pass_stops_it(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    sweep_id = make_sweep(world)
    add_result, added = scorer.add_result, []

    def full_disk(*arguments) -> None:
        if len(added) == 2:
            raise sqlite3.OperationalError("database or disk is full")
        added.append(add_result(*arguments))

    monkeypatch.setattr(scorer, "add_result", full_disk)

    exit_code = score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        assert finished_passes(conn, "sweep", sweep_id) == []
        assert len(read_pass(conn, 1)) == 4  # two revisions, two suites each
    message = capsys.readouterr().err
    assert exit_code == 1
    assert "failed: database or disk is full. The pass is not complete" in message


def test_a_scores_database_that_fails_after_a_pass_leaves_it_complete(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    # The pass has its `finished_passes` row when the comparison fails: it counts, and the
    # message must not say otherwise.
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)

    def malformed(*arguments) -> None:
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(scorer, "compare_passes", malformed)

    exit_code = score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        assert finished_passes(conn, "sweep", sweep_id) == [1, 2]
    message = capsys.readouterr().err
    assert exit_code == 1
    assert "pass 2 is complete and counts, but it could not be compared with pass 1" in message
    assert "does not count" not in message


def test_a_finished_pass_takes_no_further_row(world: World) -> None:
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)

    with closing(scores_db()) as conn:
        row = dict(conn.execute("SELECT * FROM suite_scores LIMIT 1").fetchone())
        row["revision"] = 99
        marks = ", ".join("?" for _ in row)
        with pytest.raises(sqlite3.IntegrityError, match="the pass is finished"):
            conn.execute(
                f"INSERT INTO suite_scores ({', '.join(row)}) VALUES ({marks})", tuple(row.values())
            )


def test_scoring_does_not_change_the_run_time_database(world: World) -> None:
    sweep_id = make_sweep(world)
    database = database_path(Settings())
    before = database.read_bytes()

    score(sweep=sweep_id)

    assert database.read_bytes() == before


def test_the_run_time_database_is_opened_read_only(world: World) -> None:
    make_sweep(world)

    with closing(scorer._read_only(database_path(Settings()))) as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE written_by_the_scorer (x)")


def test_a_second_scorer_is_refused_while_the_lock_is_held(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    lock = world.state / scorer.LOCK_FILE
    lock.write_text("4242\n", "utf-8")  # another devteam score is running
    sandbox = JudgingSandbox()

    exit_code = score(sandbox, sweep=sweep_id)

    assert exit_code == 1
    assert f"another `devteam score` is running: process 4242 holds {lock}" in (
        capsys.readouterr().err
    )
    assert sandbox.calls == []
    assert lock.exists()  # the lock of the other process is left alone
    lock.unlink()
    assert score(sweep=sweep_id) == 0
    assert not lock.exists()  # a pass removes its own lock


@pytest.mark.parametrize("content", [f"{SECRET}\n", "4" * 5000, ""])
def test_a_lock_file_without_a_process_id_is_not_quoted(world: World, capsys, content: str) -> None:
    sweep_id = make_sweep(world)
    (world.state / scorer.LOCK_FILE).write_text(content, "utf-8")

    exit_code = score(sweep=sweep_id)

    message = capsys.readouterr().err
    assert exit_code == 1
    assert "another `devteam score` is running: an unknown process holds" in message
    assert SECRET not in message and "4" * 20 not in message


def test_a_lock_file_that_cannot_be_written_is_refused_and_removed(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    # A full disk: the lock file can be made, but the process ID cannot be written to it.
    sweep_id = make_sweep(world)

    class FileOnAFullDisk:
        """Stands for the open lock file: the text stays in a buffer, closing it fails."""

        def __init__(self, handle: int) -> None:
            self.handle = handle

        def __enter__(self) -> "FileOnAFullDisk":
            return self

        def __exit__(self, *error) -> None:
            os.close(self.handle)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

        def write(self, text: str) -> None:
            """Take the text as a buffered file does: nothing reaches the disk yet."""

    sandbox = JudgingSandbox()

    with monkeypatch.context() as patch:
        patch.setattr(scorer.os, "fdopen", lambda handle, *_, **__: FileOnAFullDisk(handle))
        exit_code = score(sandbox, sweep=sweep_id)

    assert exit_code == 1
    assert "cannot write the lock file" in capsys.readouterr().err
    assert sandbox.calls == []
    assert not (world.state / scorer.LOCK_FILE).exists()


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs a folder that this user cannot write to",
)
def test_a_state_folder_that_cannot_be_written_is_refused(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    world.state.chmod(0o555)

    try:
        exit_code = score(sweep=sweep_id)
    finally:
        world.state.chmod(0o755)

    assert exit_code == 1
    assert "cannot make the lock file" in capsys.readouterr().err
    assert not scores_path(Settings()).exists()


def test_a_lock_file_is_removed_when_the_scorer_is_stopped_while_writing_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    sweep_id = make_sweep(world)

    def stopped(handle: int, *arguments, **options):
        os.close(handle)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(scorer.os, "fdopen", stopped)
        exit_code = score(sweep=sweep_id)

    assert exit_code == scorer.EXIT_STOPPED_BY_USER
    assert not (world.state / scorer.LOCK_FILE).exists()


def test_a_lock_of_another_scorer_is_left_alone_at_the_end(world: World) -> None:
    # During the pass someone deletes the lock by hand and starts a second scorer, which
    # writes its own lock. The first scorer must not remove that one when it ends.
    sweep_id = make_sweep(world)
    lock = world.state / scorer.LOCK_FILE

    other = f"{os.getpid() + 1}\n"  # any process ID but that of this test process

    class OtherScorerStarts(JudgingSandbox):
        def execute(self, code, tests, limits):
            lock.write_text(other, "utf-8")
            return super().execute(code, tests, limits)

    exit_code = score(OtherScorerStarts(), sweep=sweep_id)

    assert exit_code == 0
    assert lock.read_text("utf-8") == other


def test_the_scorer_reads_the_database_that_the_engine_writes(world: World) -> None:
    from devteam.orchestrator import launch

    settings = Settings()
    assert settings.state_dir / scorer.RUN_TIME_DATABASE == launch.database_path(settings)


def test_the_scoring_process_loads_no_engine_agent_or_provider_sdk() -> None:
    script = (
        "import sys\n"
        "import devteam.scoring.scorer\n"
        "loaded = [name for name in sys.modules if name.startswith(('devteam.orchestrator.launch', "
        "'devteam.orchestrator.engine', 'devteam.agents', 'devteam.llm', 'anthropic'))]\n"
        "print(sorted(loaded))\n"
    )

    result = subprocess.run(  # noqa: S603 - our own code, not model-written code
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == "[]"


# --- Review of #90, second round: checks that no test held ---


def close_again(world: World, sweep_id: str, **changes) -> None:
    """Write the closing record of a sweep again, with `changes` to its fields."""
    closure = load_closure(world.state, sweep_id)
    write_sweep_file(world, CLOSED_FILE, closure.model_copy(update=changes), sweep_id)


def test_another_closing_record_between_two_passes_is_a_difference(world: World, capsys) -> None:
    # The closing record says which run counts for each entry. Only its hash in the pass
    # conditions shows that the record was written again between two passes.
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    close_again(world, sweep_id, closed_at="2026-12-21T16:00:00.000000+00:00")
    capsys.readouterr()

    exit_code = score(sweep=sweep_id)

    out = capsys.readouterr().out
    assert exit_code == scorer.EXIT_DIFFERS
    assert "1 difference(s) from pass 1:" in out
    assert "pass condition closure_sha256:" in out


def test_another_manifest_between_two_passes_is_a_difference(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    manifest = load_manifest(world.state, sweep_id).model_copy(update={"seed": 4})
    path = write_sweep_file(world, MANIFEST_FILE, manifest, sweep_id)
    close_again(world, sweep_id, manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    capsys.readouterr()

    exit_code = score(sweep=sweep_id)

    out = capsys.readouterr().out
    assert exit_code == scorer.EXIT_DIFFERS
    assert "2 difference(s) from pass 1:" in out
    assert "pass condition manifest_sha256:" in out
    assert "pass condition closure_sha256:" in out


def test_a_sweep_closed_again_at_another_head_is_a_difference(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)
    task = PublicTask.model_validate_json((world.public / "11.json").read_text("utf-8"))
    make_engine().run_public_task(task)  # the event log goes on with a run outside the sweep
    with closing(connect(database_path(Settings()))) as conn:
        head_seq, head_hash = EventLog(conn).head()
    close_again(world, sweep_id, head_seq=head_seq, head_hash=head_hash)
    capsys.readouterr()

    exit_code = score(sweep=sweep_id)

    out = capsys.readouterr().out
    assert exit_code == scorer.EXIT_DIFFERS
    assert "3 difference(s) from pass 1:" in out
    assert f"-> {head_seq}" in out and f"-> {head_hash}" in out
    assert "pass condition head_seq:" in out and "pass condition head_hash:" in out


def test_a_run_outside_a_sweep_is_compared_without_the_head(world: World, capsys) -> None:
    # Outside a sweep the recorded head is where the event log ended when the pass began.
    # Any later run moves it on, so it is no condition of the measurement.
    tasks = [
        PublicTask.model_validate_json((world.public / f"{task_id}.json").read_text("utf-8"))
        for task_id in (11, 13)
    ]
    run_id = make_engine().run_public_task(tasks[0])
    score(run=run_id)
    make_engine().run_public_task(tasks[1])
    capsys.readouterr()

    exit_code = score(run=run_id)

    with closing(scores_db()) as conn:
        first, second = (read_conditions(conn, pass_id) for pass_id in (1, 2))
    assert first.head_seq < second.head_seq
    assert exit_code == 0
    assert "Same conditions and results as pass 1." in capsys.readouterr().out


def test_no_row_of_a_finished_pass_can_be_replaced_by_its_rowid(world: World) -> None:
    # `INSERT OR REPLACE` with the rowid of an existing row removes that row, and no DELETE
    # trigger fires. The new row has a key of its own, in a pass that is still open, so the
    # check of the row's key and the check for a finished pass both let it through.
    sweep_id = make_sweep(world)
    score(sweep=sweep_id)  # pass 1 is complete
    score(JudgingSandbox(fail_at=3), sweep=sweep_id)  # pass 2 stops and stays open

    with closing(scores_db()) as conn:
        before = read_pass(conn, 1)
        (taken,) = conn.execute("SELECT min(rowid) FROM suite_scores WHERE pass_id = 1").fetchone()
        row = dict(conn.execute("SELECT * FROM suite_scores WHERE pass_id = 2 LIMIT 1").fetchone())
        row["revision"] = 99
        marks = ", ".join("?" for _ in row)
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                f"INSERT OR REPLACE INTO suite_scores (rowid, {', '.join(row)}) "
                f"VALUES (?, {marks})",
                (taken, *row.values()),
            )
        assert read_pass(conn, 1) == before


def test_a_scores_database_of_a_newer_version_is_refused(world: World, capsys) -> None:
    sweep_id = make_sweep(world)
    newer = scores_database.SCHEMA_VERSION + 1
    with closing(scores_db()) as conn:
        conn.execute(f"PRAGMA user_version = {newer:d}")
    sandbox = JudgingSandbox()

    with pytest.raises(ScoresDatabaseError, match=f"has schema version {newer}"):
        scores_db()
    exit_code = score(sandbox, sweep=sweep_id)

    assert exit_code == 1
    assert f"has schema version {newer}, but this code knows only" in capsys.readouterr().err
    assert sandbox.calls == []


def test_the_tables_are_made_once_when_two_processes_open_a_new_scores_database(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two `devteam score` open a new file at once. Both read version 0, one makes the
    # tables, and the other must read the version again under the write lock, not make
    # them a second time. Here the other process was first, and this one read 0 before it.
    world.state.mkdir(parents=True)
    path = scores_path(Settings())
    open_scores(path).close()
    read_version, read_before = scores_database._version, [0]
    monkeypatch.setattr(
        scores_database,
        "_version",
        lambda conn: read_before.pop() if read_before else read_version(conn),
    )

    with closing(open_scores(path)) as conn:
        assert read_version(conn) == scores_database.SCHEMA_VERSION
    assert read_before == []


@pytest.mark.parametrize("change", [-1, 1])
def test_a_run_time_database_of_another_schema_version_is_refused(
    world: World, capsys, change: int
) -> None:
    # The scorer never migrates the run-time database: it reads it or refuses it.
    sweep_id = make_sweep(world)
    with closing(connect(database_path(Settings()))) as conn:
        expected = schema_version(conn)
        conn.execute(f"PRAGMA user_version = {expected + change:d}")

    exit_code = score(sweep=sweep_id)

    assert exit_code == 1
    assert (
        f"has schema version {expected + change}, but the scorer reads version {expected}"
        in capsys.readouterr().err
    )
    assert not scores_path(Settings()).exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [("task_id", 12), ("variant", "team"), ("repetition", 2), ("code_hash", "b" * 64)],
)
def test_another_revision_under_the_same_key_is_a_difference(field: str, value) -> None:
    # Rows are matched by run, revision number and suite. Two rows that match and have the
    # same result may still be about other code, another task, variant or repetition.
    key = RevisionKey(
        run_id="run-1",
        task_id=11,
        variant="single-oneshot",
        repetition=1,
        revision=1,
        code_hash="a" * 64,
    )
    row = SuiteScore(
        revision=key,
        suite="asserts",
        passed=True,
        outcomes=["pass", "pass"],
        loaded=True,
        end_reason="completed",
        final_line_seen=None,
    )
    other = row.model_copy(update={"revision": key.model_copy(update={field: value})})

    assert compare([row], [row]) == []
    assert compare([row], [other]) == [
        f"run run-1, revision 1, asserts: {field}: {getattr(key, field)} -> {value}"
    ]


def _events() -> list:
    """Every event of the run-time database, as stored."""
    with closing(connect(database_path(Settings()))) as conn:
        return EventLog(conn).read_all()
