"""Hidden-test harness: run a code text against the hidden tests of one task.

Every task has two hidden suites (protocol, section 2), and each runs as one execution in
the sandbox, under the scoring time limit:

- `asserts`: the original MBPP asserts, one test each, in order. The import lines that
  they need come first in every test, because each test runs on its own copy of the code's
  namespace.
- `plus`: the MBPP+ test script as one test. A final line, random for every execution, is
  printed after the script's last statement, and the test passes only if the output ends
  with it (`TestCase.expect_final_line`). Code that ends the script early, even with exit
  code 0, never reaches that line.

A suite passes only if the code loaded, the execution completed and every test passed. A
timeout, the memory limit, a crash or the output limit fails it. The task is solved if
both suites pass (protocol, section 6).

The result holds test numbers and outcomes only: no test text, no exception message and
no output, so nothing hidden can travel further with it (protocol, section 9).

`run_hidden_tests` takes a task ID and reads the hidden record through
`devteam.scoring.hidden_store`; `run_suites` takes the record itself.

Requirements (docs/requirements.md): F8, N4, E1.
"""

import dataclasses
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from devteam.config import Settings
from devteam.domain.models import EndReason, ExecutionReport, TestCase, TestOutcome
from devteam.sandbox.base import Sandbox, SandboxLimits
from devteam.scoring.hidden_store import HiddenRecord, load_hidden_record

SuiteName = Literal["asserts", "plus"]
FINAL_LINE_PREFIX = "devteam-plus-finished-"
PLUS_TEST_ID = "plus"


class SuiteResult(BaseModel):
    """How one hidden suite ended: numbers and outcomes, never test text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    suite: SuiteName
    passed: bool
    # One outcome per test, in order: one per original assert, or the one MBPP+ script.
    outcomes: list[TestOutcome]
    loaded: bool  # the code loaded in this execution
    end_reason: EndReason
    duration_s: float = Field(ge=0, allow_inf_nan=False)
    # MBPP+ only: whether the output ended with the line printed after the last test.
    final_line_seen: bool | None = None


class HiddenTestResult(BaseModel):
    """Both hidden suites of one task against one code text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: int
    asserts: SuiteResult
    plus: SuiteResult
    image: str  # sandbox image tag and digest

    @computed_field
    @property
    def solved(self) -> bool:
        """True if both suites passed."""
        return self.asserts.passed and self.plus.passed


def scoring_limits(settings: Settings | None = None) -> SandboxLimits:
    """Return the limits of one hidden suite: the sandbox limits with the scoring time limit."""
    settings = settings or Settings()
    return dataclasses.replace(settings.sandbox_limits(), timeout_s=settings.scoring_timeout_s)


def new_final_line() -> str:
    """Return a final line that the code under test cannot know in advance."""
    return FINAL_LINE_PREFIX + secrets.token_hex(8)


def assert_tests(record: HiddenRecord) -> list[TestCase]:
    """One test per original assert, in order, each with the import lines in front."""
    imports = "".join(f"{line}\n" for line in record.test_imports)
    return [
        TestCase(test_id=f"assert-{number}", source=imports + line)
        for number, line in enumerate(record.asserts, start=1)
    ]


def plus_test(record: HiddenRecord, final_line: str) -> TestCase:
    """The MBPP+ script as one test that prints `final_line` after its last statement.

    The line is printed on a new line, because the last output of the code under test may
    not end with one, and by the print of `builtins`, because the code may define a
    `print` of its own.
    """
    on_new_line = "\n" + final_line
    final_print = f"__import__('builtins').print({on_new_line!r})"
    return TestCase(
        test_id=PLUS_TEST_ID,
        source=f"{record.plus_test}\n{final_print}\n",
        expect_final_line=final_line,
    )


def ends_with_line(text: str, line: str) -> bool:
    """True if the last line of `text` is exactly `line` (as the sandbox runner checks it)."""
    lines = text.rstrip("\n").split("\n")
    return lines[-1].rstrip("\r") == line


def suite_result(
    suite: SuiteName, report: ExecutionReport, test_count: int, final_line: str | None = None
) -> SuiteResult:
    """Judge one suite from its execution report. Only outcomes are kept.

    An empty suite never passes: a task without hidden tests would pass any code.
    """
    outcomes = [result.outcome for result in report.results]
    loaded = report.load_error is None
    final_line_seen = None
    if final_line is not None:
        # Checked here too, not only by the runner: a sandbox that reports `pass` without
        # the line must not count.
        final_line_seen = len(report.results) == 1 and ends_with_line(
            report.results[0].stdout, final_line
        )
    passed = (
        loaded
        and report.end_reason == "completed"
        and test_count > 0
        and len(outcomes) == test_count
        and all(outcome == "pass" for outcome in outcomes)
        and final_line_seen is not False
    )
    return SuiteResult(
        suite=suite,
        passed=passed,
        outcomes=outcomes,
        loaded=loaded,
        end_reason=report.end_reason,
        duration_s=report.duration_s,
        final_line_seen=final_line_seen,
    )


def run_suites(
    code: str, record: HiddenRecord, sandbox: Sandbox, limits: SandboxLimits
) -> HiddenTestResult:
    """Run both hidden suites of `record` against `code`, one execution each."""
    asserts = assert_tests(record)
    asserts_report = sandbox.execute(code, asserts, limits)

    final_line = new_final_line()
    plus_report = sandbox.execute(code, [plus_test(record, final_line)], limits)

    return HiddenTestResult(
        task_id=record.task_id,
        asserts=suite_result("asserts", asserts_report, len(asserts)),
        plus=suite_result("plus", plus_report, 1, final_line),
        image=asserts_report.image,
    )


def run_hidden_tests(
    code: str, task_id: int, sandbox: Sandbox, limits: SandboxLimits | None = None
) -> HiddenTestResult:
    """Run the hidden tests of task `task_id` against `code` in `sandbox`.

    The record comes from the hidden data folder (`hidden_store.load_hidden_record`, which
    raises HiddenDataError for a missing or invalid record). Without `limits`, the limits
    come from the settings, with the scoring time limit.
    """
    record = load_hidden_record(task_id)
    return run_suites(code, record, sandbox, limits or scoring_limits())
