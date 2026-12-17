"""B-08: `devteam preflight` checks every reference solution and writes IDs and reason codes.

No Docker here (AGENTS.md rule 11): a scripted sandbox answers for each task and never runs
code. The hidden records are made up. The same check with real execution is in
`tests/integration/test_preflight_docker.py`, marked `docker`.
"""

import ast
import json
import re
import threading
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from devteam import cli
from devteam.config import Settings
from devteam.domain.models import ExecutionReport, TestCase, TestResult
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.docker_runner import SandboxUnavailable
from devteam.scoring import preflight
from devteam.scoring.hidden_store import (
    HiddenDataError,
    HiddenRecord,
    hidden_task_ids,
    split_excluded_task_ids,
)

IMAGE = "devteam-sandbox:3@sha256:abc"


def record(task_id: int, entry_point: str = "solve") -> HiddenRecord:
    """A made-up record. Every test line names its task, so the sandbox can tell them apart."""
    marker = f"devteam-marker-{task_id:032x}"
    return HiddenRecord(
        task_id=task_id,
        entry_point=entry_point,
        marker=marker,
        reference_solution=f"# {marker}\ndef {entry_point}(x):\n    return x  # task{task_id}\n",
        test_imports=[],
        asserts=[f"assert {entry_point}({task_id}) == {task_id}  # task{task_id}"] * 2,
        plus_test=f"# {marker}\nassert {entry_point}(-{task_id}) == -{task_id}  # task{task_id}\n",
    )


@dataclass
class Plan:
    """How a scripted task behaves: which runs pass, and how long a suite takes."""

    reference_asserts: tuple[bool, bool, bool] = (True, True, True)  # per reference run
    reference_plus: tuple[bool, bool, bool] = (True, True, True)
    none_asserts: bool = False  # does the function that returns None pass?
    none_plus: bool = False
    duration_s: float = 1.0
    timeout_runs: tuple[int, ...] = ()  # reference runs whose MBPP+ script hits the time limit


class PoolSandbox:
    """Answers each execution from the plan of its task. Never runs code.

    It tells the reference from the function that returns None by the code text, and the
    task by the `task<id>` comment in every test line. Thread-safe: the check runs tasks in
    parallel.
    """

    def __init__(self, plans: dict[int, Plan]) -> None:
        self.plans = plans
        self.executions: Counter[tuple[int, str, str]] = Counter()
        self.lock = threading.Lock()
        self.fail_on: int | None = None  # raise SandboxUnavailable for this task

    def execute(
        self, code: str, tests: Sequence[TestCase], limits: SandboxLimits
    ) -> ExecutionReport:
        task_id = int(re.search(r"task(\d+)", tests[0].source).group(1))
        if task_id == self.fail_on:
            raise SandboxUnavailable("docker could not start the sandbox: made up")
        kind = "none" if "return None" in code else "reference"
        suite = "plus" if tests[0].test_id == "plus" else "asserts"
        with self.lock:
            run = self.executions[(task_id, kind, suite)]
            self.executions[(task_id, kind, suite)] += 1
        plan = self.plans[task_id]
        if kind == "reference" and suite == "plus" and run in plan.timeout_runs:
            return timed_out(tests, limits)
        if kind == "reference":
            passes = (plan.reference_plus if suite == "plus" else plan.reference_asserts)[run]
        else:
            passes = plan.none_plus if suite == "plus" else plan.none_asserts
        results = [
            TestResult(
                test_id=test.test_id,
                outcome="pass" if passes else "fail",
                message="" if passes else f"AssertionError (line 1: {test.source})",
                stdout=f"{test.expect_final_line}\n" if passes and test.expect_final_line else "",
                truncated=False,
                duration_s=0.01,
            )
            for test in tests
        ]
        return ExecutionReport(
            load_error=None,
            results=results,
            end_reason="completed",
            duration_s=plan.duration_s,
            image=IMAGE,
        )


def timed_out(tests: Sequence[TestCase], limits: SandboxLimits) -> ExecutionReport:
    """What the Docker sandbox reports when the time limit stops the first test."""
    results = [
        TestResult(
            test_id=test.test_id,
            outcome="timeout" if number == 0 else "not_run",
            message="the time limit was reached during this test" if number == 0 else "",
            stdout="",
            truncated=False,
            duration_s=0,
        )
        for number, test in enumerate(tests)
    ]
    return ExecutionReport(
        load_error=None,
        results=results,
        end_reason="timeout",
        duration_s=limits.timeout_s + 0.5,  # measured until the container is stopped
        image=IMAGE,
    )


# Scoring time limit 60 s by default, so a suite may take 20 s.
PLANS = {
    2: Plan(),  # eligible
    3: Plan(reference_asserts=(False, False, False)),
    4: Plan(reference_plus=(False, False, False)),
    5: Plan(reference_plus=(True, False, True)),
    6: Plan(duration_s=20.5),
    7: Plan(none_asserts=True),
    8: Plan(none_plus=True),
    9: Plan(duration_s=20.0),  # exactly a third: still eligible
}
EXPECTED = {
    2: None,
    3: "reference_fails_asserts",
    4: "reference_fails_plus",
    5: "reference_flaky",
    6: "reference_too_slow",
    7: "none_passes_asserts",
    8: "none_passes_plus",
    9: None,
    10: "split_excluded",
    11: "record_invalid",
}


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A hidden folder with the made-up pool, and a state folder for the result."""
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    for task_id in PLANS:
        (hidden / f"{task_id}.json").write_text(record(task_id).model_dump_json(), "utf-8")
    # Task 10: excluded by the split. Task 11: a record whose function name is no name.
    (hidden / "excluded.json").write_text(
        json.dumps([{"task_id": 10, "reason": "the tests call no top-level function"}]), "utf-8"
    )
    (hidden / "11.json").write_text(record(11, entry_point="not a name").model_dump_json(), "utf-8")
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(hidden))
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("DEVTEAM_SCORING_TIMEOUT_S", raising=False)
    monkeypatch.delenv("DEVTEAM_SWEEP_CONCURRENCY", raising=False)
    return tmp_path


def run_check(sandbox, **options) -> int:
    return preflight.main(sandbox=sandbox, **options)


def result_file(folders: Path) -> Path:
    return folders / "state" / "preflight" / "result.json"


def written_result(folders: Path) -> dict:
    return json.loads(result_file(folders).read_text(encoding="utf-8"))


# --- Criterion: every pool task's reference runs three times against both suites ---


def test_every_pool_task_is_checked_three_times(folders) -> None:
    sandbox = PoolSandbox(PLANS)

    assert run_check(sandbox) == 0

    for task_id in PLANS:
        for suite in ("asserts", "plus"):
            assert sandbox.executions[(task_id, "reference", suite)] == 3
            assert sandbox.executions[(task_id, "none", suite)] == 1
    assert written_result(folders)["pool_size"] == 10


def test_split_excluded_tasks_are_listed(folders) -> None:
    sandbox = PoolSandbox(PLANS)

    run_check(sandbox)

    excluded = {item["task_id"]: item["reason"] for item in written_result(folders)["excluded"]}
    assert excluded[10] == "split_excluded"
    assert not any(key[0] == 10 for key in sandbox.executions)  # nothing to run for it


# --- Criterion: eligible only if all three runs pass, each within a third of the limit ---


def test_each_task_gets_the_expected_verdict(folders) -> None:
    run_check(PoolSandbox(PLANS))

    result = written_result(folders)
    verdicts = {task_id: None for task_id in result["eligible"]}
    verdicts |= {item["task_id"]: item["reason"] for item in result["excluded"]}
    assert verdicts == EXPECTED


def test_a_task_is_eligible_only_if_all_three_runs_pass(folders) -> None:
    run_check(PoolSandbox(PLANS))

    assert written_result(folders)["eligible"] == [2, 9]


def test_a_flaky_reference_is_excluded(folders) -> None:
    run_check(PoolSandbox(PLANS))

    assert {"task_id": 5, "reason": "reference_flaky"} in written_result(folders)["excluded"]


def test_a_slow_reference_is_excluded(folders, monkeypatch) -> None:
    monkeypatch.setenv("DEVTEAM_SCORING_TIMEOUT_S", "90")  # a third is 30 s now

    run_check(PoolSandbox(PLANS))

    result = written_result(folders)
    assert 6 in result["eligible"]  # 20.5 s is within 30 s
    assert result["max_suite_s"] == 30
    assert result["scoring_timeout_s"] == 90


@pytest.mark.parametrize(
    ("asserts", "plus", "reason"),
    [
        ((False, False, False), (False, False, False), "reference_fails_asserts"),
        ((True, False, True), (False, False, False), "reference_fails_plus"),
        ((True, True, False), (True, True, True), "reference_flaky"),
        ((True, True, True), (False, True, True), "reference_flaky"),
    ],
)
def test_the_reason_names_the_first_problem(folders, asserts, plus, reason) -> None:
    run_check(PoolSandbox(PLANS | {2: Plan(reference_asserts=asserts, reference_plus=plus)}))

    assert {"task_id": 2, "reason": reason} in written_result(folders)["excluded"]


@pytest.mark.parametrize(
    ("plan", "reason"),
    [
        (Plan(timeout_runs=(0, 1, 2)), "reference_too_slow"),  # never finishes: not failing
        (Plan(timeout_runs=(1,)), "reference_too_slow"),  # finishes twice: not flaky
        # Slow but finished: the failure says more than the time.
        (Plan(reference_plus=(True, False, True), duration_s=20.5), "reference_flaky"),
    ],
)
def test_only_a_timeout_comes_before_pass_and_fail(folders, plan, reason) -> None:
    run_check(PoolSandbox(PLANS | {2: plan}))

    assert {"task_id": 2, "reason": reason} in written_result(folders)["excluded"]


# --- Criterion: IDs and reason codes only, no test text ---


def test_the_output_holds_ids_and_reason_codes_only(folders) -> None:
    run_check(PoolSandbox(PLANS))

    folder = folders / "state" / "preflight"
    assert sorted(path.name for path in folder.iterdir()) == ["eligible.txt", "result.json"]
    written = "".join(path.read_text(encoding="utf-8") for path in folder.iterdir())
    for task_id in [*PLANS, 11]:
        hidden = record(task_id)
        for text in [*hidden.asserts, hidden.marker, hidden.reference_solution, "solve("]:
            assert text not in written
    assert "the tests call no top-level function" not in written  # the split's reason text
    assert set(written_result(folders)) == {
        "pool_size",
        "eligible",
        "excluded",
        "runs_per_task",
        "scoring_timeout_s",
        "max_suite_s",
        "image",
        "finished_at",
    }


def test_eligible_txt_holds_one_id_per_line_with_unix_line_ends(folders) -> None:
    run_check(PoolSandbox(PLANS))

    data = (folders / "state" / "preflight" / "eligible.txt").read_bytes()
    assert data == b"2\n9\n"


def test_written_results_load_back(folders) -> None:
    run_check(PoolSandbox(PLANS))

    result = preflight.load_result()
    assert preflight.load_eligible_ids() == [2, 9]
    assert result.reasons()["split_excluded"] == 1
    assert result.image == IMAGE
    assert preflight.PreflightResult.model_validate_json(result.model_dump_json()) == result


def test_loading_without_a_result_says_what_to_run(folders) -> None:
    with pytest.raises(preflight.PreflightError, match="devteam preflight"):
        preflight.load_eligible_ids()


def test_a_damaged_result_is_refused(folders) -> None:
    run_check(PoolSandbox(PLANS))
    data = written_result(folders)
    data["eligible"].append(3)  # 3 is excluded too
    result_file(folders).write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(preflight.PreflightError, match="not a valid reference check result"):
        preflight.load_eligible_ids()


# --- Criterion: a function that returns None fails every task, each suite on its own ---


def test_none_must_fail_each_suite_separately(folders) -> None:
    plans = PLANS | {2: Plan(none_asserts=True, none_plus=False)}

    run_check(PoolSandbox(plans))

    assert {"task_id": 2, "reason": "none_passes_asserts"} in written_result(folders)["excluded"]


def test_the_none_function_takes_any_arguments_and_returns_none() -> None:
    code = preflight.none_function("remove_Occ")

    function = ast.parse(code).body[0]
    assert function.name == "remove_Occ"
    assert function.args.vararg.arg == "args" and function.args.kwarg.arg == "kwargs"
    assert function.args.args == [] and function.args.kwonlyargs == []


@pytest.mark.parametrize("name", ["not a name", "def", "x(): pass\nimport os\ndef y", "", "1st"])
def test_the_none_function_refuses_a_name_that_is_no_name(name) -> None:
    with pytest.raises(ValueError, match="not a valid function name"):
        preflight.none_function(name)


# --- A Docker failure is no result of a task ---


def test_a_sandbox_failure_stops_the_check_and_writes_nothing(folders, capsys) -> None:
    sandbox = PoolSandbox(PLANS)
    sandbox.fail_on = 5

    exit_code = run_check(sandbox, jobs=2)

    error = capsys.readouterr().err
    assert exit_code == 1
    assert "could not start the sandbox" in error
    assert "Nothing was written." in error
    assert not (folders / "state").exists()


def test_a_failed_check_leaves_the_previous_result_whole(folders) -> None:
    run_check(PoolSandbox(PLANS))
    before = result_file(folders).read_bytes()
    sandbox = PoolSandbox(PLANS)
    sandbox.fail_on = 7

    assert run_check(sandbox) == 1

    assert result_file(folders).read_bytes() == before
    leftovers = [p.name for p in result_file(folders).parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_an_interrupted_write_leaves_no_partial_file(folders, monkeypatch) -> None:
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(preflight.os, "replace", interrupted)

    with pytest.raises(KeyboardInterrupt):
        preflight.write_result(
            preflight.PreflightResult(
                pool_size=1,
                eligible=[2],
                excluded=[],
                runs_per_task=3,
                scoring_timeout_s=60,
                max_suite_s=20,
                image=IMAGE,
                finished_at="2026-12-17T12:00:00Z",
            ),
            folders / "out",
        )

    assert list((folders / "out").iterdir()) == []


def test_the_image_changing_during_the_check_is_an_error(folders, capsys) -> None:
    class SwitchesImage(PoolSandbox):
        def execute(self, code, tests, limits):
            report = super().execute(code, tests, limits)
            changed = "devteam-sandbox:3@sha256:def" if "task7" in tests[0].source else IMAGE
            return report.model_copy(update={"image": changed})

    assert run_check(SwitchesImage(PLANS)) == 1
    assert "image changed" in capsys.readouterr().err


# --- The pool, the options and the command line ---


def test_an_empty_hidden_folder_says_to_run_the_split(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "hidden").mkdir()
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(tmp_path / "hidden"))
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(tmp_path / "state"))

    assert run_check(PoolSandbox({})) == 1
    assert "devteam data split" in capsys.readouterr().err


def test_a_missing_hidden_folder_says_to_run_the_split(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(tmp_path / "nowhere"))

    assert run_check(PoolSandbox({})) == 1
    assert "devteam data split" in capsys.readouterr().err


def test_only_record_file_names_count_as_tasks(folders) -> None:
    hidden = folders / "hidden"
    for name in ["notes.txt", "07.json", "x.json", "²3.json", "12.JSON", "0.json"]:
        (hidden / name).write_text("{}", encoding="utf-8")
    (hidden / "13.json").mkdir()  # a folder is no record

    assert hidden_task_ids() == [2, 3, 4, 5, 6, 7, 8, 9, 11]


@pytest.mark.parametrize(
    "content",
    ['{"task_id": 3}', '[{"task_id": "3"}]', '[{"task_id": true}]', "[{}]", "[3]", "not json"],
)
def test_an_invalid_excluded_list_is_refused_without_quoting_it(folders, content) -> None:
    (folders / "hidden" / "excluded.json").write_text(content, encoding="utf-8")

    with pytest.raises(HiddenDataError) as error:
        split_excluded_task_ids()

    assert content not in str(error.value)


def test_no_excluded_list_means_none_excluded(folders) -> None:
    (folders / "hidden" / "excluded.json").unlink()

    assert split_excluded_task_ids() == []


def test_the_tasks_option_prints_and_writes_nothing(folders, capsys) -> None:
    sandbox = PoolSandbox(PLANS)

    assert run_check(sandbox, task_ids=[3, 10]) == 0

    output = capsys.readouterr().out
    assert "task 3: reference_fails_asserts" in output
    assert "task 10: split_excluded" in output
    assert "nothing was written" in output
    assert {key[0] for key in sandbox.executions} == {3}
    assert not (folders / "state").exists()


def test_the_tasks_option_refuses_tasks_outside_the_pool(folders, capsys) -> None:
    assert run_check(PoolSandbox(PLANS), task_ids=[2, 99]) == 1
    assert "not in the pool: [99]" in capsys.readouterr().err


def test_the_number_of_jobs_does_not_change_the_result(folders) -> None:
    run_check(PoolSandbox(PLANS), jobs=1)
    one = written_result(folders)
    run_check(PoolSandbox(PLANS), jobs=5)
    five = written_result(folders)

    assert {key: value for key, value in one.items() if key != "finished_at"} == {
        key: value for key, value in five.items() if key != "finished_at"
    }


def test_jobs_default_to_the_sweep_concurrency(folders, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEVTEAM_SWEEP_CONCURRENCY", "3")

    run_check(PoolSandbox(PLANS))

    assert "3 at a time" in capsys.readouterr().out


def test_the_command_line_passes_jobs_and_tasks(monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(preflight, "main", lambda **options: seen.update(options) or 0)

    assert cli.main(["preflight", "--jobs", "2", "--tasks", "3", "4"]) == 0
    assert seen == {"jobs": 2, "task_ids": [3, 4]}


@pytest.mark.parametrize("argv", [["--jobs", "0"], ["--jobs", "x"], ["--tasks", "-1"], ["--tasks"]])
def test_the_command_line_refuses_bad_numbers(argv, capsys) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["preflight", *argv])

    assert exit_info.value.code == 2


def test_the_default_check_uses_the_scoring_time_limit(folders, monkeypatch) -> None:
    seen: list[float] = []

    class Recording(PoolSandbox):
        def execute(self, code, tests, limits):
            seen.append(limits.timeout_s)
            return super().execute(code, tests, limits)

    monkeypatch.setenv("DEVTEAM_SCORING_TIMEOUT_S", "45")

    run_check(Recording(PLANS))

    assert set(seen) == {45}
    assert Settings().scoring_timeout_s == 45


def test_hollow_tasks_are_reported_with_a_warning(folders, capsys) -> None:
    run_check(PoolSandbox(PLANS))

    output = capsys.readouterr().out
    assert "Warning: a function that returns None passed 2 task(s)" in output
    assert "--jobs 1 --tasks" in output  # task 5 is flaky and task 6 slow


def test_a_clean_pool_prints_no_warning(folders, capsys) -> None:
    run_check(PoolSandbox({task_id: Plan() for task_id in PLANS}))

    output = capsys.readouterr().out
    assert "Warning" not in output and "Note" not in output
    assert "Eligible: 8." in output
