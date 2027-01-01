"""What each call of the loop may see: one input type per cell of the protocol's table.

docs/protocol.md, section 3, has the table "What each call can see". Its two columns are
the variants with a blind tester (`team`, `team-noplanner`) and the variants that write
their tests with the code in view (`single-iter`, `team-notester`). Each cell is a type:

| Call           | Blind tester             | Code in view              |
|----------------|--------------------------|---------------------------|
| plan           | `PlanView`               | `PlanView`                |
| code           | `CodeView`               | `CodeView`                |
| tests          | `BlindTestsView`         | `InViewTestsView`         |
| change request | `BlindChangeRequestView` | `InViewChangeRequestView` |
| revise         | `BlindReviseView`        | `InViewReviseView`        |

The plan call and the code call come before any test exists, so they see the same in both
columns. The protocol's table has no row for the plan call: it sees the task only.

The loop, which arrives with a later step of B-22, builds one of these from stored
artifacts for every call in the table and hands the role nothing else. A repair call has
no type here: the role that made the failed call builds it. `single-oneshot` does not use
these types: its role gets the `TaskView`.

A type has no field for what its call may not see and rejects unknown fields. No field
of these types has a default, so a plan that was forgotten is an error and not a run
without a plan. For the blind tester the table therefore holds by construction: the types
it takes, `BlindTestsView` and `BlindChangeRequestView`, have no field for the code, for
the plan steps or for the text of a load error, and their `for_call` builds them from the
plan and the report, so the choice of what the tester gets is made here, next to the
table. No type extends another, so a role can refuse any type but its own. Which of the
two revise types the code author gets is the engine's choice, made from the variant's
switch.

What the blind tester does see of the code is what the code does when the tests run:
outcomes, exception texts and output. A test can make the code show itself that way; the
types do not stop that, and the protocol does not ask them to.

No type has a field for the token cap, the tokens used or left, the iteration limit or a
revision number: agents are never told how much budget is left.

Where the table leaves room, B-22 decided:

- "Task" is the task as agents see it (`TaskView`): text, signature and visible examples.
- `revise` also sees the latest revision, which it has to change. It sees every change
  request and every execution report of the run, as the table says in the plural.
- The blind change request sees the report of the latest execution only.
- A prompt shows an execution report as a `ReportView`: no durations and no image, which
  say nothing about the code and differ from one execution to the next, and at most the
  first `MAX_OUTPUT_CHARS` characters of a load error and of each test's output.
- The text of a load error can quote the line of the code that failed. The blind tester
  gets a `BlindReportView`, which only says whether the code loaded.
- The message of a failed test quotes the line of the test that failed
  (`devteam.sandbox`). The code author sees execution reports in every variant, so next
  to a blind tester it sees the failing lines of the tests, never the suite.

Requirements (docs/requirements.md): F2, F3, F4, F5, F6, E2.
"""

from typing import Self

from pydantic import Field, StrictBool

from devteam.domain.models import (
    MAX_MESSAGE_CHARS,
    ChangeRequest,
    EndReason,
    ExecutionReport,
    FrozenModel,
    NonBlank,
    Plan,
    TaskView,
    TestOutcome,
    TestResult,
    TestSuite,
)

# A prompt shows at most this many characters of a load error and of a test's output.
MAX_OUTPUT_CHARS = 2000


class ResultView(FrozenModel):
    """How one test ended, as a prompt shows it."""

    test_id: str = Field(min_length=1)
    outcome: TestOutcome
    # Exception type and text, and the line of the test where it was raised.
    message: str = Field(max_length=MAX_MESSAGE_CHARS)
    stdout: str = Field(max_length=MAX_OUTPUT_CHARS)  # the start of the test's output
    truncated: bool  # the output was cut, by the sandbox or here

    @classmethod
    def from_result(cls, result: TestResult) -> Self:
        """Return what a prompt may show of `result`."""
        return cls(
            test_id=result.test_id,
            outcome=result.outcome,
            message=result.message,  # a `TestResult` cuts it to MAX_MESSAGE_CHARS
            stdout=result.stdout[:MAX_OUTPUT_CHARS],
            truncated=result.truncated or len(result.stdout) > MAX_OUTPUT_CHARS,
        )


def _code_loaded(report: ExecutionReport) -> bool:
    """Say whether the code loaded. A sandbox sets `load_error` whenever it did not, also
    when loading was stopped from outside (`devteam.sandbox.docker_runner.build_report`)."""
    return report.load_error is None


class ReportView(FrozenModel):
    """One execution report as a prompt shows it: no durations and no image."""

    code_loaded: StrictBool  # False: loading the code raised an error or was stopped
    # The start of the error text. It can quote the line of the code that failed.
    load_error: str | None = Field(max_length=MAX_OUTPUT_CHARS)
    results: list[ResultView]  # one per test, in order
    end_reason: EndReason

    @classmethod
    def from_report(cls, report: ExecutionReport) -> Self:
        """Return what a prompt may show of `report`."""
        load_error = report.load_error
        if load_error is not None:
            load_error = load_error[:MAX_OUTPUT_CHARS]
        return cls(
            code_loaded=_code_loaded(report),
            load_error=load_error,
            results=[ResultView.from_result(result) for result in report.results],
            end_reason=report.end_reason,
        )


class BlindReportView(FrozenModel):
    """One execution report as the blind tester sees it: a `ReportView` without the text
    of a load error. That text can quote the code, so the tester only learns whether the
    code loaded."""

    code_loaded: StrictBool  # False: loading the code raised an error or was stopped
    results: list[ResultView]  # one per test, in order
    end_reason: EndReason

    @classmethod
    def from_report(cls, report: ExecutionReport) -> Self:
        """Return what the blind tester may see of `report`."""
        return cls(
            code_loaded=_code_loaded(report),
            results=[ResultView.from_result(result) for result in report.results],
            end_reason=report.end_reason,
        )


def _criteria(plan: Plan | None) -> list[str]:
    """Return the part of the plan that the blind tester gets; nothing without a plan."""
    return [] if plan is None else list(plan.acceptance_criteria)


class PlanView(FrozenModel):
    """The plan call: the task only."""

    task: TaskView


class CodeView(FrozenModel):
    """The code call, which writes revision 1: the task and the plan if there is one."""

    task: TaskView
    plan: Plan | None  # None without a plan call


class BlindTestsView(FrozenModel):
    """The tests call of a blind tester: the task and the plan's acceptance criteria."""

    task: TaskView
    acceptance_criteria: list[NonBlank]  # empty without a plan call

    @classmethod
    def for_call(cls, task: TaskView, plan: Plan | None) -> Self:
        """Build the input from the plan: its acceptance criteria and not its steps."""
        return cls(task=task, acceptance_criteria=_criteria(plan))


class InViewTestsView(FrozenModel):
    """The tests call with the code in view: the task, the whole plan and revision 1."""

    task: TaskView
    plan: Plan | None
    code: NonBlank  # revision 1


class BlindChangeRequestView(FrozenModel):
    """The change request of a blind tester: its own tests and the latest report."""

    task: TaskView
    acceptance_criteria: list[NonBlank]
    tests: TestSuite
    report: BlindReportView  # of the latest execution

    @classmethod
    def for_call(
        cls, task: TaskView, plan: Plan | None, tests: TestSuite, report: ExecutionReport
    ) -> Self:
        """Build the input from the plan and the latest report: the plan's acceptance
        criteria and not its steps, the report without the text of a load error."""
        return cls(
            task=task,
            acceptance_criteria=_criteria(plan),
            tests=tests,
            report=BlindReportView.from_report(report),
        )


class InViewChangeRequestView(FrozenModel):
    """The change request with the code in view: everything the run has produced so far."""

    task: TaskView
    plan: Plan | None
    tests: TestSuite
    revisions: list[NonBlank] = Field(min_length=1)  # the code of each, oldest first
    reports: list[ReportView] = Field(min_length=1)  # of every execution, oldest first
    change_requests: list[ChangeRequest]  # the earlier ones, oldest first


class BlindReviseView(FrozenModel):
    """The revise call next to a blind tester: no test, only what the executions reported."""

    task: TaskView
    plan: Plan | None
    code: NonBlank  # the latest revision
    change_requests: list[ChangeRequest] = Field(min_length=1)  # oldest first
    reports: list[ReportView] = Field(min_length=1)  # of every execution, oldest first


class InViewReviseView(FrozenModel):
    """The revise call with the tests in view: as `BlindReviseView`, plus the tests."""

    task: TaskView
    plan: Plan | None
    tests: TestSuite
    code: NonBlank  # the latest revision
    change_requests: list[ChangeRequest] = Field(min_length=1)  # oldest first
    reports: list[ReportView] = Field(min_length=1)  # of every execution, oldest first
