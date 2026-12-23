"""Tests of `devteam report` and the metrics it prints (backlog B-18).

A sweep is made by the sweep runner with a stand-in model, scored by the scorer with a fake
sandbox that judges code by a word in it, and then reported: no network, no Docker, and no
code is run. Task 11 gets correct code, task 12 wrong code, and the answer for task 13 is
not valid output, so its runs fail without a revision.
"""

import math
import os
import threading
from collections.abc import Sequence
from contextlib import closing
from fractions import Fraction
from pathlib import Path

import pytest
from pydantic import ValidationError

from devteam.benchmark import public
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
from devteam.evaluation import report, runner
from devteam.evaluation.manifest import load_closure, load_manifest
from devteam.evaluation.metrics import broken_start_rules, final_revision, summarize
from devteam.llm.call_log import read_calls
from devteam.llm.client import LLMRequest, LLMResponse, RequestPart, TokenUsage
from devteam.llm.pricing import cost_usd
from devteam.orchestrator.engine import Engine
from devteam.orchestrator.launch import database_path
from devteam.orchestrator.roles import MalformedOutputError, ModelCall
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.docker_runner import SandboxUnavailable
from devteam.scoring import hidden_store, scorer
from devteam.scoring.hidden_store import HiddenRecord
from devteam.scoring.scores import finished_passes, open_scores, read_pass, scores_path
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

pytestmark = pytest.mark.usefixtures("run_process")

DEV = [11, 12, 13]
IMAGE = "devteam-sandbox:3@sha256:fake"
INPUT_TOKENS, OUTPUT_TOKENS = 300, 100  # per call


class CodeLLM:
    """Correct code for task 11, wrong code for task 12, no valid output for task 13.

    `words` replaces the word in the code of a task; `output_tokens` is billed per call.
    """

    def __init__(
        self, words: dict[int, str] | None = None, output_tokens: int = OUTPUT_TOKENS
    ) -> None:
        """Start with no call."""
        self.words = {11: "CORRECT", 12: "WRONG"} | (words or {})
        self.output_tokens = output_tokens
        self.calls = 0
        self._lock = threading.Lock()

    def count_input_tokens(self, request: LLMRequest) -> int:
        """Count one token per four characters of the prompt, rounded up."""
        return math.ceil(sum(len(part.text) for part in request.parts) / 4)

    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse:
        """Answer by the task named at the start of the prompt."""
        with self._lock:
            self.calls += 1
        task = request.parts[0].text.split(":")[0]
        if task == "Task 13":
            text = "this is not a code revision"
        else:
            word = self.words[int(task.removeprefix("Task "))]
            text = CodeRevision(code=f"def f():\n    return '{word}'\n").model_dump_json()
        usage = TokenUsage(input_tokens=INPUT_TOKENS, output_tokens=self.output_tokens)
        return LLMResponse(text=text, usage=usage, model_id="claude-haiku-5-5", stop="end")


class LoadingSandbox:
    """The run-time sandbox: every code loads. The calls in `fail_calls` raise `error`."""

    def __init__(self, fail_calls: Sequence[int] = (), error: Exception | None = None) -> None:
        """`fail_calls` are numbers of calls, from 1. By default they fail like a bug."""
        self.error = error or RuntimeError("a bug in the test sandbox")
        self.fail_calls = set(fail_calls)
        self.count = 0
        self._lock = threading.Lock()

    def execute(self, code: str, tests: Sequence, limits: SandboxLimits) -> ExecutionReport:
        """Return a report of a load with no test, or raise for a failing call."""
        with self._lock:
            self.count += 1
            number = self.count
        if number in self.fail_calls:
            raise self.error
        return ExecutionReport(
            load_error=None, results=[], end_reason="completed", duration_s=0.1, image="fake"
        )


class StubAuthor:
    """Stand-in for the single agent; output that is no revision is malformed."""

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Ask the model once and parse its answer; no repair call."""
        request = LLMRequest(
            role="single",
            call_kind="code",
            prompt_version="test-stub",
            parts=[RequestPart(origin="task_field", text=task.text)],
            output_schema=CodeRevision.model_json_schema(),
        )
        try:
            return CodeRevision.model_validate_json(call_model(request).text)
        except ValidationError as error:
            raise MalformedOutputError(str(error)) from error


class JudgingSandbox:
    """The scoring sandbox: code with the word CORRECT passes every test. Never runs code.

    Code with ONLY_ASSERTS or ONLY_PLUS passes that suite and fails the other. The MBPP+ suite
    is the one with an expected final line.
    """

    def execute(
        self, code: str, tests: Sequence[TestCase], limits: SandboxLimits
    ) -> ExecutionReport:
        """Pass or fail every test by the word in the code."""
        suite = "ONLY_PLUS" if any(test.expect_final_line for test in tests) else "ONLY_ASSERTS"
        good = "CORRECT" in code or suite in code
        results = [
            TestResult(
                test_id=test.test_id,
                outcome="pass" if good else "fail",
                message="" if good else "AssertionError",
                stdout=f"{test.expect_final_line}\n" if good and test.expect_final_line else "",
                truncated=False,
                duration_s=0.01,
            )
            for test in tests
        ]
        return ExecutionReport(
            load_error=None, results=results, end_reason="completed", duration_s=0.02, image=IMAGE
        )


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Settings from the environment only, public and hidden records, a made-up dev list."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setitem(hidden_store.HiddenDataSettings.model_config, "env_file", None)
    for name in list(os.environ):
        if name.startswith("DEVTEAM_") or name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name)
    folders = {name: tmp_path / name for name in ("var", "public", "hidden", "splits")}
    for folder in folders.values():
        folder.mkdir()
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(folders["var"]))
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(folders["public"]))
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(folders["hidden"]))
    monkeypatch.setenv("DEVTEAM_SWEEP_CONCURRENCY", "1")
    monkeypatch.setattr(public, "SPLITS_DIR", folders["splits"])
    (folders["splits"] / "dev.txt").write_text("".join(f"{task}\n" for task in DEV), "utf-8")
    for task_id in DEV:
        task = PublicTask(
            task_id=task_id,
            text=f"Task {task_id}: write f.",
            signature=FunctionSignature(name="f", parameters=[]),
        )
        (folders["public"] / f"{task_id}.json").write_text(task.model_dump_json(), "utf-8")
        marker = f"devteam-marker-{task_id:032x}"
        record = HiddenRecord(
            task_id=task_id,
            entry_point="f",
            marker=marker,
            reference_solution=f"# {marker}\ndef f():\n    return 'CORRECT'\n",
            test_imports=[],
            asserts=["assert f() == 'CORRECT'"],
            plus_test=f"# {marker}\nassert f() == 'CORRECT'\n",
        )
        (folders["hidden"] / f"{task_id}.json").write_text(record.model_dump_json(), "utf-8")
    return folders["var"]


def make_engine(sandbox: LoadingSandbox | None = None, llm: CodeLLM | None = None) -> Engine:
    """Build an engine on the database of the settings."""
    return Engine(
        database=database_path(Settings()),
        client=llm or CodeLLM(),
        call_parameters={"provider": "scripted", "model": "scripted-llm", "effort": "medium"},
        token_cap=30_000,
        sandbox=sandbox or LoadingSandbox(),
        sandbox_limits=SandboxLimits(timeout_s=5),
        code_author=StubAuthor(),
    )


def make_sweep(
    state: Path, sandbox: LoadingSandbox | None = None, llm: CodeLLM | None = None
) -> str:
    """Run a sweep over the dev list, one variant, two repetitions; return its id."""
    engine = make_engine(sandbox, llm)
    runner.eval_command(
        task_list="dev", variants=["single-oneshot"], repetitions=2, seed=5, engine=engine
    )
    (folder,) = (state / "sweeps").iterdir()
    return folder.name


def score(sweep_id: str) -> int:
    """Score a sweep with the judging sandbox."""
    return scorer.score_command(sweep=sweep_id, sandbox=JudgingSandbox(), image_check=lambda: IMAGE)


# --- B-18: `devteam report` prints pass rate, tokens and USD per variant of a scored sweep ---


def test_the_report_prints_pass_rate_tokens_and_usd_per_variant(state: Path, capsys) -> None:
    sweep_id = make_sweep(state)
    score(sweep_id)
    capsys.readouterr()

    exit_code = report.report_command(sweep=sweep_id)

    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if line.startswith("single-oneshot"))
    calls = 6  # 3 tasks x 2 repetitions, one call each
    usd = cost_usd("claude-haiku-5-5", calls * INPUT_TOKENS, calls * OUTPUT_TOKENS)
    assert exit_code == 0
    # Task 11 is solved in both repetitions, 12 and 13 in none: (1 + 0 + 0) / 3 = 33.3%.
    assert line.split() == [
        "single-oneshot",
        "6",
        "2",
        "33.3%",
        str(calls * INPUT_TOKENS),
        str(calls * OUTPUT_TOKENS),
        str(INPUT_TOKENS + OUTPUT_TOKENS),
        f"{usd:.4f}",
    ]
    assert "model ids returned by the provider: claude-haiku-5-5" in out
    assert "warning" not in out


def test_the_pass_rate_averages_repetitions_first_then_tasks(state: Path) -> None:
    sweep_id = make_sweep(state)
    score(sweep_id)

    (summary,) = _summaries(state, sweep_id)

    assert summary.pass_rate == Fraction(1, 3)
    assert (summary.runs, summary.solved) == (6, 2)
    assert summary.usd == cost_usd("claude-haiku-5-5", 6 * INPUT_TOKENS, 6 * OUTPUT_TOKENS)


def test_a_run_is_solved_only_if_both_hidden_suites_pass(state: Path) -> None:
    sweep_id = make_sweep(state, llm=CodeLLM(words={11: "ONLY_ASSERTS", 12: "ONLY_PLUS"}))
    score(sweep_id)
    with closing(open_scores(scores_path(Settings()))) as conn:
        passed = {(row.revision.task_id, row.suite) for row in read_pass(conn, 1) if row.passed}

    (summary,) = _summaries(state, sweep_id)

    assert passed == {(11, "asserts"), (12, "plus")}  # each passes one suite only
    assert (summary.solved, summary.pass_rate) == (0, 0)


def test_only_official_runs_count_and_reused_calls_are_counted_once(state: Path) -> None:
    sweep_id = make_sweep(state, LoadingSandbox(fail_calls=[1]))  # run 1 interrupted
    runner.eval_command(
        resume=sweep_id,
        engine=make_engine(),
    )
    score(sweep_id)

    (summary,) = _summaries(state, sweep_id)

    # The interrupted run is scored too, but only the run of the closing record counts; its
    # call was answered from the log, so the sweep has 6 billed calls, not 7.
    assert (summary.runs, summary.solved) == (6, 2)
    assert (summary.input_tokens, summary.output_tokens) == (6 * INPUT_TOKENS, 6 * OUTPUT_TOKENS)


def test_a_voided_start_is_reported_apart_from_the_official_runs(state: Path, capsys) -> None:
    gone = LoadingSandbox(fail_calls=[1], error=SandboxUnavailable("the daemon is gone"))
    # The voided start bills other tokens than the official runs, so they cannot be mixed up.
    sweep_id = make_sweep(state, gone, CodeLLM(output_tokens=7))
    runner.eval_command(resume=sweep_id, engine=make_engine())
    score(sweep_id)
    capsys.readouterr()

    exit_code = report.report_command(sweep=sweep_id)

    (summary,) = _summaries(state, sweep_id)
    out = capsys.readouterr().out
    voided_call = cost_usd("claude-haiku-5-5", INPUT_TOKENS, 7)
    assert exit_code == 0
    # Seven billed calls: six of official runs and one of the voided start.
    assert (summary.runs, summary.input_tokens) == (6, 6 * INPUT_TOKENS)
    assert summary.output_tokens == 6 * OUTPUT_TOKENS
    assert (summary.voided, summary.voided_usd) == (1, voided_call)
    assert "voided and started again: single-oneshot 1 (docker_failure 1)" in out
    assert "start rule broken" not in out


def test_a_new_start_after_a_final_event_is_a_warning(state: Path, capsys) -> None:
    sweep_id = make_sweep(state, LoadingSandbox(fail_calls=[3]))  # stays open after task 12
    task = PublicTask.model_validate_json((state.parent / "public" / "11.json").read_text("utf-8"))
    for start in (2, 3):  # by hand: the runner never does this
        make_engine().run_in_sweep(
            task, sweep_id=sweep_id, variant="single-oneshot", repetition=1, start=start
        )

    broken = broken_start_rules(load_manifest(state, sweep_id), _events())

    where = "task 11, single-oneshot, repetition 1: start"
    assert broken == [
        f"{where} 2 came after start 1 had a final event",
        f"{where} 3 is above 2",
        f"{where} 3 came after start 2 had a final event",
    ]


def test_the_report_prints_a_broken_start_rule(state: Path, monkeypatch, capsys) -> None:
    sweep_id = make_sweep(state)
    score(sweep_id)
    capsys.readouterr()
    monkeypatch.setattr(report, "broken_start_rules", lambda *args: ["task 11: start 2 ..."])

    report.report_command(sweep=sweep_id)

    assert "warning: start rule broken" in capsys.readouterr().out


def test_a_changed_event_log_is_not_reported(state: Path, capsys) -> None:
    sweep_id = make_sweep(state)
    score(sweep_id)
    with closing(connect(database_path(Settings()))) as conn:  # an edit outside the app
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET created_at = 'edited' WHERE seq = 1")

    exit_code = report.report_command(sweep=sweep_id)

    assert exit_code == 1
    assert "the event log fails its hash check at event 1" in capsys.readouterr().err


def test_a_missing_run_time_database_is_refused_and_not_created(state: Path, capsys) -> None:
    sweep_id = make_sweep(state)
    score(sweep_id)
    database = database_path(Settings())
    database.unlink()

    exit_code = report.report_command(sweep=sweep_id)

    assert exit_code == 1
    assert "there is no run-time database" in capsys.readouterr().err
    assert not database.exists()


def test_a_closing_record_changed_after_scoring_is_refused(state: Path, capsys) -> None:
    sweep_id = make_sweep(state)
    score(sweep_id)
    path = state / "sweeps" / sweep_id / "closed.json"
    path.write_bytes(path.read_bytes() + b"\n")

    exit_code = report.report_command(sweep=sweep_id)

    assert exit_code == 1
    assert "changed after scoring pass 1" in capsys.readouterr().err


def test_a_failed_run_without_a_revision_has_no_final_revision(state: Path) -> None:
    sweep_id = make_sweep(state)
    closure = load_closure(state, sweep_id)
    events = _events()

    finals = {
        run.task_id: final_revision([event for event in events if event.run_id == run.run_id])
        for run in closure.runs
    }

    assert finals == {11: 1, 12: 1, 13: None}


def test_a_sweep_that_is_not_scored_is_refused(state: Path, capsys) -> None:
    sweep_id = make_sweep(state)

    exit_code = report.report_command(sweep=sweep_id)

    assert exit_code == 1
    assert f"run `uv run devteam score --sweep {sweep_id}`" in capsys.readouterr().err


def test_a_sweep_that_is_not_closed_is_refused(state: Path, capsys) -> None:
    sweep_id = make_sweep(state, LoadingSandbox(fail_calls=[1]))

    exit_code = report.report_command(sweep=sweep_id)

    assert exit_code == 1
    assert "is not closed" in capsys.readouterr().err


def test_a_pass_that_did_not_finish_is_not_reported(state: Path, capsys) -> None:
    sweep_id = make_sweep(state)

    class Failing(JudgingSandbox):
        def execute(self, code, tests, limits):
            raise SandboxUnavailable("the Docker daemon went away")

    scorer.score_command(sweep=sweep_id, sandbox=Failing(), image_check=lambda: IMAGE)
    capsys.readouterr()

    exit_code = report.report_command(sweep=sweep_id)

    assert exit_code == 1
    assert "no complete scoring pass" in capsys.readouterr().err


def test_the_report_uses_the_latest_complete_pass(state: Path, capsys) -> None:
    sweep_id = make_sweep(state)
    score(sweep_id)
    score(sweep_id)
    capsys.readouterr()

    report.report_command(sweep=sweep_id)

    assert "scoring pass 2" in capsys.readouterr().out


def test_more_than_one_returned_model_id_is_a_warning(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    sweep_id = make_sweep(state)
    score(sweep_id)
    capsys.readouterr()
    monkeypatch.setattr(report, "model_ids", lambda calls: ["claude-haiku-5-5", "other"])

    report.report_command(sweep=sweep_id)

    assert "warning: a sweep must use exactly one model" in capsys.readouterr().out


def _events() -> list:
    """Every event of the run-time database."""
    with closing(connect(database_path(Settings()))) as conn:
        return EventLog(conn).read_all()


def _summaries(state: Path, sweep_id: str) -> list:
    """The summaries of the latest complete pass, as the report computes them."""
    with closing(open_scores(scores_path(Settings()))) as scores:
        rows = read_pass(scores, finished_passes(scores, "sweep", sweep_id)[-1])
    with closing(connect(database_path(Settings()))) as conn:
        calls = read_calls(conn, sweep_id)
    return summarize(
        load_manifest(state, sweep_id), load_closure(state, sweep_id), _events(), rows, calls
    )
