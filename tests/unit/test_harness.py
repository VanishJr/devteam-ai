"""B-07: the hidden-test harness builds both suites and judges them, on made-up records.

No Docker here (AGENTS.md rule 11): a scripted sandbox stands in and never runs code. The
same cases with real execution in the sandbox are in
`tests/integration/test_hidden_harness.py`, marked `docker`.
"""

import ast
import json
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from devteam.config import Settings
from devteam.domain.models import ExecutionReport, TestCase, TestResult
from devteam.sandbox.base import SandboxLimits
from devteam.scoring import harness
from devteam.scoring.hidden_store import HiddenDataError, HiddenRecord

MARKER = "devteam-marker-" + "7" * 32
RECORD = HiddenRecord(
    task_id=7,
    entry_point="add",
    marker=MARKER,
    reference_solution=f"# {MARKER}\ndef add(a, b):\n    return a + b\n",
    test_imports=["import math"],
    asserts=[
        "assert add(1, 2) == 3",
        "assert add(-1, 1) == 0",
        "assert math.isclose(add(0.1, 0.2), 0.3)",
    ],
    plus_test=(
        f"# {MARKER}\n"
        "inputs = [[1, 2], [3, 4]]\n"
        "results = [3, 7]\n"
        "for inp, exp in zip(inputs, results):\n"
        "    assert add(*inp) == exp\n"
    ),
)
CODE = "def add(a, b):\n    return a + b\n"
LIMITS = SandboxLimits(timeout_s=60)

# What a scripted sandbox answers for one test: (outcome, stdout, message).
Answer = tuple[str, str, str]


class ScriptedSandbox:
    """Answers each test with `answer(test)` and records every call. Never runs code."""

    def __init__(
        self,
        answer: Callable[[TestCase], Answer],
        end_reason: str = "completed",
        load_error: str | None = None,
    ) -> None:
        self.answer = answer
        self.end_reason = end_reason
        self.load_error = load_error
        self.calls: list[tuple[str, tuple[TestCase, ...], SandboxLimits]] = []

    def execute(
        self, code: str, tests: Sequence[TestCase], limits: SandboxLimits
    ) -> ExecutionReport:
        self.calls.append((code, tuple(tests), limits))
        results = []
        for test in tests:
            outcome, stdout, message = ("not_run", "", "") if self.load_error else self.answer(test)
            results.append(
                TestResult(
                    test_id=test.test_id,
                    outcome=outcome,
                    message=message,
                    stdout=stdout,
                    truncated=False,
                    duration_s=0.01,
                )
            )
        return ExecutionReport(
            load_error=self.load_error,
            results=results,
            end_reason=self.end_reason,
            duration_s=0.5,
            image="devteam-sandbox:1@sha256:abc",
        )


def correct(test: TestCase) -> Answer:
    """A correct solution: every test passes and the MBPP+ script prints its final line."""
    stdout = f"{test.expect_final_line}\n" if test.expect_final_line else ""
    return ("pass", stdout, "")


def returns_none(test: TestCase) -> Answer:
    """A function that returns None: every assert fails, with the assert in the message."""
    line = test.source.splitlines()[-1]
    return ("fail", "", f"AssertionError (line 2: {line})")


# --- Criterion: the harness runs the asserts one by one and the MBPP+ script, under the
# scoring time limit ---


def test_each_assert_is_its_own_test_with_the_imports_before_it() -> None:
    sandbox = ScriptedSandbox(correct)

    harness.run_suites(CODE, RECORD, sandbox, LIMITS)

    code, tests, _ = sandbox.calls[0]
    assert code == CODE
    assert [test.test_id for test in tests] == ["assert-1", "assert-2", "assert-3"]
    assert [test.source for test in tests] == [f"import math\n{line}" for line in RECORD.asserts]
    assert all(test.expect_final_line is None for test in tests)


def test_the_plus_script_runs_as_one_test_with_a_final_line() -> None:
    sandbox = ScriptedSandbox(correct)

    harness.run_suites(CODE, RECORD, sandbox, LIMITS)

    code, tests, _ = sandbox.calls[1]
    assert code == CODE
    assert len(tests) == 1
    (test,) = tests
    final_line = test.expect_final_line
    assert final_line is not None and final_line.startswith(harness.FINAL_LINE_PREFIX)
    # The line starts on a new line and is printed by the real print, whatever the code did.
    on_new_line = "\n" + final_line
    final_print = f"__import__('builtins').print({on_new_line!r})"
    assert test.source == f"{RECORD.plus_test}\n{final_print}\n"
    ast.parse(test.source)  # the script and the final print still form valid Python


def test_every_execution_gets_a_new_final_line() -> None:
    sandbox = ScriptedSandbox(correct)

    harness.run_suites(CODE, RECORD, sandbox, LIMITS)
    harness.run_suites(CODE, RECORD, sandbox, LIMITS)

    finals = [tests[0].expect_final_line for _, tests, _ in sandbox.calls[1::2]]
    assert finals[0] != finals[1]


def test_both_suites_run_under_the_scoring_time_limit() -> None:
    settings = Settings(_env_file=None, scoring_timeout_s=42, sandbox_memory_mb=300)
    sandbox = ScriptedSandbox(correct)

    harness.run_suites(CODE, RECORD, sandbox, harness.scoring_limits(settings))

    limits = [call[2] for call in sandbox.calls]
    assert len(limits) == 2
    assert all(limit.timeout_s == 42 for limit in limits)
    assert all(limit.memory_mb == 300 for limit in limits)  # the other limits stay as set


def test_the_default_limits_come_from_the_settings(hidden_folder, monkeypatch) -> None:
    monkeypatch.setenv("DEVTEAM_SCORING_TIMEOUT_S", "33")
    sandbox = ScriptedSandbox(correct)

    harness.run_hidden_tests(CODE, 7, sandbox)

    assert [call[2].timeout_s for call in sandbox.calls] == [33, 33]


@pytest.fixture
def hidden_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A hidden data folder that holds RECORD as task 7."""
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(tmp_path))
    (tmp_path / "7.json").write_text(RECORD.model_dump_json(), encoding="utf-8")
    return tmp_path


def test_a_task_id_is_looked_up_in_the_hidden_folder(hidden_folder) -> None:
    sandbox = ScriptedSandbox(correct)

    result = harness.run_hidden_tests(CODE, 7, sandbox, LIMITS)

    assert result.task_id == 7
    assert [test.source for test in sandbox.calls[0][1]] == [
        f"import math\n{line}" for line in RECORD.asserts
    ]


def test_a_task_without_a_hidden_record_says_what_to_run(hidden_folder) -> None:
    with pytest.raises(HiddenDataError, match="devteam data split"):
        harness.run_hidden_tests(CODE, 8, ScriptedSandbox(correct), LIMITS)


def test_a_record_of_another_task_is_refused(hidden_folder) -> None:
    (hidden_folder / "9.json").write_text(RECORD.model_dump_json(), encoding="utf-8")

    with pytest.raises(HiddenDataError, match="holds task 7, not task 9"):
        harness.run_hidden_tests(CODE, 9, ScriptedSandbox(correct), LIMITS)


def test_an_invalid_record_is_refused_without_quoting_it(hidden_folder) -> None:
    broken = json.loads(RECORD.model_dump_json()) | {"asserts": "assert add(1, 2) == 3"}
    (hidden_folder / "7.json").write_text(json.dumps(broken), encoding="utf-8")

    with pytest.raises(HiddenDataError) as error:
        harness.run_hidden_tests(CODE, 7, ScriptedSandbox(correct), LIMITS)

    assert "asserts" in str(error.value)
    assert "add(1, 2)" not in str(error.value)


@pytest.mark.parametrize(
    "script", ["", "\n  \n", f"# {MARKER}\n", f"# {MARKER}\n\n    # no code\n"]
)
def test_a_record_whose_plus_script_holds_no_code_is_refused(hidden_folder, script) -> None:
    # Such a script would only print the final line, so any code that loads would pass it.
    empty = json.loads(RECORD.model_dump_json()) | {"plus_test": script}
    (hidden_folder / "7.json").write_text(json.dumps(empty), encoding="utf-8")

    with pytest.raises(HiddenDataError, match=r"check the fields \['plus_test'\]"):
        harness.run_hidden_tests(CODE, 7, ScriptedSandbox(correct), LIMITS)


def test_an_unknown_key_of_a_record_is_not_quoted(hidden_folder) -> None:
    # In a damaged file, the name of a key can be hidden text too.
    damaged = json.loads(RECORD.model_dump_json()) | {RECORD.asserts[0]: True}
    (hidden_folder / "7.json").write_text(json.dumps(damaged), encoding="utf-8")

    with pytest.raises(HiddenDataError) as error:
        harness.run_hidden_tests(CODE, 7, ScriptedSandbox(correct), LIMITS)

    assert "check the fields ['(unknown field)']" in str(error.value)
    assert RECORD.asserts[0] not in str(error.value)


@pytest.mark.parametrize("task_id", [True, 0, -3, "7", "../public/7", 7.0])
def test_a_task_id_must_be_a_whole_number_from_1_up(hidden_folder, task_id) -> None:
    with pytest.raises(HiddenDataError, match="whole number"):
        harness.run_hidden_tests(CODE, task_id, ScriptedSandbox(correct), LIMITS)


# --- Criterion: the MBPP+ script passes only if the final line is seen ---


def test_the_plus_suite_fails_without_the_final_line() -> None:
    # A sandbox that says "pass" although the line never came: exit code 0 alone is not enough.
    sandbox = ScriptedSandbox(lambda test: ("pass", "some output\n", ""))

    result = harness.run_suites(CODE, RECORD, sandbox, LIMITS)

    assert result.plus.final_line_seen is False
    assert result.plus.passed is False
    assert result.asserts.passed is True
    assert result.solved is False


def test_a_final_line_printed_before_other_output_does_not_count() -> None:
    def early(test: TestCase) -> Answer:
        stdout = f"{test.expect_final_line}\nlater output\n" if test.expect_final_line else ""
        return ("pass", stdout, "")

    result = harness.run_suites(CODE, RECORD, ScriptedSandbox(early), LIMITS)

    assert result.plus.passed is False


# --- Criterion: results are kept per suite, and per test for the original asserts ---


def test_results_are_kept_per_suite_and_per_assert() -> None:
    def second_assert_fails(test: TestCase) -> Answer:
        return ("fail", "", "AssertionError") if test.test_id == "assert-2" else correct(test)

    result = harness.run_suites(CODE, RECORD, ScriptedSandbox(second_assert_fails), LIMITS)

    assert result.asserts.suite == "asserts"
    assert result.asserts.outcomes == ["pass", "fail", "pass"]
    assert result.asserts.passed is False
    assert result.plus.suite == "plus"
    assert result.plus.outcomes == ["pass"]
    assert result.plus.passed is True
    assert result.solved is False


def test_results_hold_no_test_text() -> None:
    def chatty(test: TestCase) -> Answer:
        # Messages and output that repeat the hidden tests, as a failing run would.
        return ("fail", test.source, f"AssertionError (line 2: {test.source})")

    result = harness.run_suites(CODE, RECORD, ScriptedSandbox(chatty), LIMITS)

    dumped = result.model_dump_json()
    for hidden in [*RECORD.asserts, MARKER, "inputs = [[1, 2], [3, 4]]", "import math"]:
        assert hidden not in dumped
    assert set(json.loads(dumped)) == {"task_id", "asserts", "plus", "image"}


@pytest.mark.parametrize("answer", [correct, returns_none], ids=["solved", "not solved"])
def test_a_saved_result_can_be_loaded_again(answer) -> None:
    result = harness.run_suites(CODE, RECORD, ScriptedSandbox(answer), LIMITS)

    loaded = harness.HiddenTestResult.model_validate_json(result.model_dump_json())

    assert loaded == result
    assert loaded.solved is result.solved


# --- Criterion: on made-up records, a correct solution passes and the rest fail ---


def test_a_correct_solution_passes() -> None:
    result = harness.run_suites(CODE, RECORD, ScriptedSandbox(correct), LIMITS)

    assert result.solved is True
    assert result.asserts.outcomes == ["pass", "pass", "pass"]
    assert result.plus.final_line_seen is True
    assert result.image == "devteam-sandbox:1@sha256:abc"


def test_a_function_that_returns_none_fails() -> None:
    result = harness.run_suites(CODE, RECORD, ScriptedSandbox(returns_none), LIMITS)

    assert result.asserts.outcomes == ["fail", "fail", "fail"]
    assert result.plus.outcomes == ["fail"]
    assert result.solved is False


def test_code_that_does_not_load_fails_both_suites() -> None:
    sandbox = ScriptedSandbox(correct, load_error="SystemExit: 0")

    result = harness.run_suites(CODE, RECORD, sandbox, LIMITS)

    assert result.asserts.loaded is False and result.asserts.passed is False
    assert result.plus.loaded is False and result.plus.passed is False
    assert result.asserts.outcomes == ["not_run", "not_run", "not_run"]


@pytest.mark.parametrize("end_reason", ["crashed", "timeout", "out_of_memory", "output_limit"])
def test_an_execution_stopped_early_fails_even_if_every_test_passed(end_reason) -> None:
    # Exit code 0 in the middle of the script ends the execution as `crashed`.
    result = harness.run_suites(CODE, RECORD, ScriptedSandbox(correct, end_reason), LIMITS)

    assert result.asserts.end_reason == end_reason
    assert result.asserts.passed is False
    assert result.plus.passed is False


def test_a_missing_test_result_fails_the_suite() -> None:
    class DropsTheLastResult(ScriptedSandbox):
        def execute(self, code, tests, limits):
            report = super().execute(code, tests, limits)
            return report.model_copy(update={"results": report.results[:-1]})

    result = harness.run_suites(CODE, RECORD, DropsTheLastResult(correct), LIMITS)

    assert result.asserts.passed is False
    assert result.plus.passed is False


def test_an_empty_assert_suite_never_passes() -> None:
    record = RECORD.model_copy(update={"asserts": []})

    result = harness.run_suites(CODE, record, ScriptedSandbox(correct), LIMITS)

    assert result.asserts.passed is False
    assert result.solved is False


# --- Criterion: the hidden data folder is resolved only inside hidden_store ---

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "devteam"
HIDDEN_STORE = SOURCE_ROOT / "scoring" / "hidden_store.py"


def is_text(node: ast.AST, *values: str) -> bool:
    """True if `node` is a string constant with one of `values`."""
    return isinstance(node, ast.Constant) and node.value in values


def resolves_the_hidden_folder(source: str) -> list[str]:
    """Lines that resolve the hidden folder themselves instead of asking hidden_store.

    That is: the settings class, its field `hidden_data_dir` read as an attribute, the name
    of its variable, or the default path, whole or joined from its parts. Calling the
    function `hidden_data_dir()` is asking hidden_store, also as
    `hidden_store.hidden_data_dir()`. Docstrings may name the folder.
    """
    nodes = list(ast.walk(ast.parse(source)))
    # A string that is a statement of its own is a docstring: it does nothing.
    docstrings = {id(node.value) for node in nodes if isinstance(node, ast.Expr)}
    asking = {
        id(node.func)
        for node in nodes
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "hidden_store"
    }
    found = []
    for node in nodes:
        if isinstance(node, ast.Name) and node.id == "HiddenDataSettings":
            found.append(f"line {node.lineno}: HiddenDataSettings")
        elif isinstance(node, ast.alias) and node.name == "HiddenDataSettings":
            found.append("import of HiddenDataSettings")
        elif isinstance(node, ast.Attribute) and node.attr == "HiddenDataSettings":
            found.append(f"line {node.lineno}: .HiddenDataSettings")
        elif isinstance(node, ast.Attribute) and node.attr == "hidden_data_dir":
            if id(node) not in asking:
                found.append(f"line {node.lineno}: .hidden_data_dir")
        elif is_text(node, "DEVTEAM_HIDDEN_DATA_DIR"):
            found.append(f"line {node.lineno}: the variable of the folder")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings and "data/hidden" in node.value.replace("\\", "/"):
                found.append(f"line {node.lineno}: the default path")
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):  # ... / "hidden"
            if is_text(node.right, "hidden"):
                found.append(f"line {node.lineno}: the default path in parts")
        elif isinstance(node, ast.Call):  # Path("data", "hidden"), folder.joinpath("hidden")
            function = getattr(node.func, "attr", getattr(node.func, "id", None))
            joins = function in ("Path", "join", "joinpath")
            if joins and any(is_text(argument, "hidden") for argument in node.args):
                found.append(f"line {node.lineno}: the default path in parts")
    return found


def test_only_hidden_store_resolves_the_hidden_folder() -> None:
    offenders = {
        str(path.relative_to(SOURCE_ROOT)): found
        for path in sorted(SOURCE_ROOT.rglob("*.py"))
        if path != HIDDEN_STORE
        and (found := resolves_the_hidden_folder(path.read_text(encoding="utf-8")))
    }

    assert offenders == {}
    assert resolves_the_hidden_folder(HIDDEN_STORE.read_text(encoding="utf-8")) != []


@pytest.mark.parametrize(
    "source",
    [
        "from devteam.scoring.hidden_store import HiddenDataSettings",
        "folder = settings.hidden_data_dir",
        "folder = Path('data/hidden')",
        "folder = REPO_ROOT / 'data' / 'hidden'",
        "folder = Path('data', 'hidden')",
        "folder = os.environ['DEVTEAM_HIDDEN_DATA_DIR']",
        "folder = os.path.join(DATA, 'hidden')",
        "folder = DATA.joinpath('hidden')",
        "folder = hidden_store.HiddenDataSettings().hidden_data_dir",
        "settings = hidden_store.HiddenDataSettings().model_dump()",
    ],
)
def test_the_folder_check_finds_each_way_of_resolving_it(source) -> None:
    assert resolves_the_hidden_folder(source) != []


@pytest.mark.parametrize(
    "source",
    [
        "from devteam.scoring.hidden_store import hidden_data_dir\nfolder = hidden_data_dir()",
        "from devteam.scoring import hidden_store\nfolder = hidden_store.hidden_data_dir()",
        'def scores():\n    """Never reads data/hidden itself."""',
        "message = 'Set DEVTEAM_HIDDEN_DATA_DIR to a folder under data/.'",
        "count = counts.get('hidden')",
    ],
    ids=["function", "function of the module", "docstring", "text of a message", "other word"],
)
def test_the_folder_check_lets_other_code_through(source) -> None:
    assert resolves_the_hidden_folder(source) == []
