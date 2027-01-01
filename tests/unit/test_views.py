"""The input types of the loop's calls (backlog B-22).

One type per cell of the table "What each call can see" (docs/protocol.md, section 3).
`FIELDS` below is that table as field names. `reachable` walks into the nested types, so
a field added anywhere under an input type shows up here, where a reviewer sees it next
to the table.
"""

import itertools
from typing import Any, get_args

import pytest
from pydantic import BaseModel, ValidationError

from devteam.domain.models import (
    MAX_MESSAGE_CHARS,
    ChangeRequest,
    ExecutionReport,
    FunctionSignature,
    Plan,
    TaskView,
    TestCase,
    TestResult,
    TestSuite,
)
from devteam.domain.views import (
    MAX_OUTPUT_CHARS,
    BlindChangeRequestView,
    BlindReportView,
    BlindReviseView,
    BlindTestsView,
    CodeView,
    InViewChangeRequestView,
    InViewReviseView,
    InViewTestsView,
    PlanView,
    ReportView,
    ResultView,
)
from devteam.sandbox.docker_runner import build_report

FIELDS = {
    PlanView: {"task"},
    CodeView: {"task", "plan"},
    BlindTestsView: {"task", "acceptance_criteria"},
    InViewTestsView: {"task", "plan", "code"},
    BlindChangeRequestView: {"task", "acceptance_criteria", "tests", "report"},
    InViewChangeRequestView: {"task", "plan", "tests", "revisions", "reports", "change_requests"},
    BlindReviseView: {"task", "plan", "code", "change_requests", "reports"},
    InViewReviseView: {"task", "plan", "tests", "code", "change_requests", "reports"},
}
# What the task, the tests and a test result are made of, in every cell that has them.
TASK_PATHS = {
    "task.text",
    "task.signature.name",
    "task.signature.parameters",
    "task.visible_examples",
}
TESTS_PATHS = {"tests.tests.test_id", "tests.tests.source", "tests.tests.expect_final_line"}
RESULT_FIELDS = {"test_id", "outcome", "message", "stdout", "truncated"}

TASK = TaskView(
    text="Write a function that adds two numbers.",
    signature=FunctionSignature(name="add", parameters=["a", "b"]),
)
PLAN = Plan(steps=["Add the two numbers."], acceptance_criteria=["add(1, 2) is 3"])
CODE = "def add(a, b):\n    return a - b\n"
SUITE = TestSuite(tests=[TestCase(test_id="sum", source="assert add(1, 2) == 3")])
REQUEST = ChangeRequest(failed_tests=[], what_to_change="Add, do not subtract.")


def result(stdout: str = "", truncated: bool = False) -> TestResult:
    """A failed test with the given output."""
    return TestResult(
        test_id="sum",
        outcome="fail",
        message="AssertionError (line 1: assert add(1, 2) == 3)",
        stdout=stdout,
        truncated=truncated,
        duration_s=0.25,
    )


def report(*results: TestResult, load_error: str | None = None) -> ExecutionReport:
    """An execution report as a sandbox returns it."""
    return ExecutionReport(
        load_error=load_error,
        results=list(results),
        end_reason="completed",
        duration_s=1.5,
        image="devteam-sandbox:3@sha256:abc",
    )


SHOWN = ReportView.from_report(report(result()))
SHOWN_BLIND = BlindReportView.from_report(report(result()))


def types_in(annotation: Any) -> list[Any]:
    """The types an annotation is made of: `list[Plan | None]` gives `Plan` and `NoneType`."""
    inner = get_args(annotation)
    if not inner:
        return [annotation]
    return [found for part in inner for found in types_in(part)]


def reachable(model: type[BaseModel], prefix: str = "") -> set[str]:
    """Every field a value of `model` can carry, nested types included, as dotted paths.

    A field that takes a model or something else, such as `TestSuite | str`, is listed
    with the model's paths and under its own name.
    """
    paths = set()
    for name, field in model.model_fields.items():
        parts = [part for part in types_in(field.annotation) if part is not type(None)]
        nested = [part for part in parts if isinstance(part, type) and issubclass(part, BaseModel)]
        if len(nested) < len(parts):  # the field takes something that is not a model
            paths.add(f"{prefix}{name}")
        for inner in nested:
            paths |= reachable(inner, f"{prefix}{name}.")
    return paths


def test_the_walk_lists_a_field_that_takes_a_model_or_a_text_under_its_own_name_too() -> None:
    class Loose(BaseModel):
        tests: TestSuite | str
        plan: Plan | None

    assert reachable(Loose) == {
        "tests",
        *TESTS_PATHS,
        "plan.steps",
        "plan.acceptance_criteria",
    }


@pytest.mark.parametrize(("view", "fields"), FIELDS.items())
def test_each_cell_of_the_table_is_a_type_with_exactly_its_fields(
    view: type, fields: set[str]
) -> None:
    assert set(view.model_fields) == fields


def test_the_blind_tester_can_be_handed_nothing_that_holds_or_quotes_the_code() -> None:
    # No code, no plan steps and no text of a load error, at any depth.
    assert reachable(BlindTestsView) == {*TASK_PATHS, "acceptance_criteria"}
    assert reachable(BlindChangeRequestView) == {
        *TASK_PATHS,
        "acceptance_criteria",
        *TESTS_PATHS,
        "report.code_loaded",
        *(f"report.results.{name}" for name in RESULT_FIELDS),
        "report.end_reason",
    }


def test_no_input_type_can_carry_the_budget_a_limit_or_a_revision_number() -> None:
    leaves = {path.rsplit(".", 1)[-1] for view in FIELDS for path in reachable(view)}

    # Every field name under the eight input types. None is about the token cap, tokens
    # used or left, the iteration limit, revisions left or the number of a revision.
    assert leaves == {
        "text",
        "name",
        "parameters",
        "visible_examples",
        "steps",
        "acceptance_criteria",
        "code",
        "revisions",
        "test_id",
        "source",
        "expect_final_line",
        "code_loaded",
        "load_error",
        "outcome",
        "message",
        "stdout",
        "truncated",
        "end_reason",
        "expected",
        "actual",
        "what_to_change",
    }


def test_a_report_in_a_prompt_has_no_durations_and_no_image() -> None:
    assert reachable(ReportView) == {
        "code_loaded",
        "load_error",
        *(f"results.{name}" for name in RESULT_FIELDS),
        "end_reason",
    }
    assert set(ResultView.model_fields) == RESULT_FIELDS
    shown = ReportView.from_report(report(result(stdout="1\n")))

    assert shown.model_dump() == {
        "code_loaded": True,
        "load_error": None,
        "results": [
            {
                "test_id": "sum",
                "outcome": "fail",
                "message": "AssertionError (line 1: assert add(1, 2) == 3)",
                "stdout": "1\n",
                "truncated": False,
            }
        ],
        "end_reason": "completed",
    }


@pytest.mark.parametrize(
    ("view", "values", "not_shown"),
    [
        (PlanView, {"task": TASK}, {"plan": PLAN}),
        (CodeView, {"task": TASK, "plan": PLAN}, {"tests": SUITE}),
        (BlindTestsView, {"task": TASK, "acceptance_criteria": []}, {"code": CODE}),
        (BlindTestsView, {"task": TASK, "acceptance_criteria": []}, {"plan": PLAN}),
        (
            BlindChangeRequestView,
            {"task": TASK, "acceptance_criteria": [], "tests": SUITE, "report": SHOWN_BLIND},
            {"code": CODE},
        ),
        (
            BlindChangeRequestView,
            {"task": TASK, "acceptance_criteria": [], "tests": SUITE, "report": SHOWN_BLIND},
            {"revisions": [CODE]},
        ),
        (
            BlindReviseView,
            {
                "task": TASK,
                "plan": None,
                "code": CODE,
                "change_requests": [REQUEST],
                "reports": [SHOWN],
            },
            {"tests": SUITE},
        ),
    ],
)
def test_a_type_refuses_what_its_call_may_not_see(
    view: type, values: dict, not_shown: dict
) -> None:
    view(**values)  # valid without the extra field
    with pytest.raises(ValidationError, match="extra_forbidden"):
        view(**values, **not_shown)


def test_no_input_type_extends_another_so_a_role_can_refuse_any_type_but_its_own() -> None:
    for one, other in itertools.permutations(FIELDS, 2):
        assert not issubclass(one, other)
    assert not issubclass(BlindReportView, ReportView)
    assert not issubclass(ReportView, BlindReportView)


@pytest.mark.parametrize("view", [*FIELDS, ReportView, BlindReportView, ResultView])
def test_every_type_is_immutable_refuses_unknown_fields_and_has_no_default(view: type) -> None:
    # With a default, a forgotten plan would turn a run of `team` into `team-noplanner`.
    assert all(field.is_required() for field in view.model_fields.values())
    assert view.model_config["frozen"] is True
    assert view.model_config["extra"] == "forbid"


def test_an_input_cannot_be_changed_after_it_is_built() -> None:
    view = BlindTestsView(task=TASK, acceptance_criteria=["add(1, 2) is 3"])

    with pytest.raises(ValidationError, match="frozen"):
        view.task = TaskView(text="Another task.", signature=None)


# The execution report in a prompt.


# A load error that quotes the code, in the form of the sandbox (`describe` in its runner).
QUOTING = 'File "<solution>", line 2\n    return a +* b  # CODE-MARKER\nSyntaxError: invalid syntax'


def sandbox_report(events: list[dict], end_reason: str = "completed") -> ExecutionReport:
    """A report built the way the Docker sandbox builds it from the events of its runner."""
    return build_report(
        SUITE.tests, events, end_reason, exit_code=0, timeout_s=10, duration_s=0.5, image="fake"
    )


def test_the_blind_tester_learns_that_the_code_did_not_load_but_not_the_error_text() -> None:
    did_not_load = sandbox_report(
        [{"event": "started"}, {"event": "load_error", "message": QUOTING}, {"event": "done"}]
    )
    assert did_not_load.load_error == QUOTING

    blind = BlindReportView.from_report(did_not_load)

    assert blind.model_dump() == {
        "code_loaded": False,
        "results": [
            {
                "test_id": "sum",
                "outcome": "not_run",
                "message": "",
                "stdout": "",
                "truncated": False,
            }
        ],
        "end_reason": "completed",
    }
    assert "CODE-MARKER" not in blind.model_dump_json()
    # The code author sees the same report with the text.
    full = ReportView.from_report(did_not_load)
    assert (full.code_loaded, full.load_error) == (False, QUOTING)
    assert full.results == blind.results


def test_a_load_that_was_stopped_from_outside_counts_as_not_loaded() -> None:
    stopped = sandbox_report([{"event": "started"}], end_reason="timeout")

    assert not BlindReportView.from_report(stopped).code_loaded
    assert not ReportView.from_report(stopped).code_loaded
    assert ReportView.from_report(stopped).load_error == (
        "the code did not finish loading within the time limit of 10 s"
    )


def test_code_that_loaded_is_reported_as_loaded_whatever_its_tests_did() -> None:
    assert BlindReportView.from_report(report(result())).code_loaded
    assert ReportView.from_report(report(result())).code_loaded
    # Stopped in the middle of a test: the code did load.
    stopped = sandbox_report([{"event": "started"}, {"event": "loaded"}], end_reason="timeout")
    assert (stopped.load_error, stopped.results[0].outcome) == (None, "timeout")
    assert BlindReportView.from_report(stopped).code_loaded
    assert ReportView.from_report(stopped).code_loaded


def test_whether_the_code_loaded_is_a_flag_and_not_something_that_looks_like_one() -> None:
    with pytest.raises(ValidationError, match="bool_type"):
        BlindReportView(code_loaded="yes", results=[], end_reason="completed")
    with pytest.raises(ValidationError, match="bool_type"):
        ReportView(code_loaded="yes", load_error=None, results=[], end_reason="completed")


def test_the_blind_inputs_are_built_from_the_plan_and_the_report_without_what_is_not_shown() -> (
    None
):
    plan = Plan(steps=["STEP-MARKER: add them."], acceptance_criteria=["CRITERION-MARKER"])
    did_not_load = report(load_error=QUOTING)

    for_tests = BlindTestsView.for_call(TASK, plan)
    for_change = BlindChangeRequestView.for_call(TASK, plan, SUITE, did_not_load)

    assert for_tests == BlindTestsView(task=TASK, acceptance_criteria=["CRITERION-MARKER"])
    assert for_change == BlindChangeRequestView(
        task=TASK,
        acceptance_criteria=["CRITERION-MARKER"],
        tests=SUITE,
        report=BlindReportView.from_report(did_not_load),
    )
    for view in (for_tests, for_change):
        text = view.model_dump_json()
        assert "CRITERION-MARKER" in text
        assert "STEP-MARKER" not in text and "CODE-MARKER" not in text
    # Without a plan call there are no criteria.
    assert BlindTestsView.for_call(TASK, None).acceptance_criteria == []
    assert (
        BlindChangeRequestView.for_call(TASK, None, SUITE, did_not_load).acceptance_criteria == []
    )


@pytest.mark.parametrize("full_report", [SHOWN, report(result())])
def test_the_blind_change_request_refuses_a_report_with_the_error_text(
    full_report: ReportView | ExecutionReport,
) -> None:
    with pytest.raises(ValidationError):
        BlindChangeRequestView(
            task=TASK, acceptance_criteria=[], tests=SUITE, report=full_report.model_dump()
        )
    with pytest.raises(ValidationError):
        BlindChangeRequestView(task=TASK, acceptance_criteria=[], tests=SUITE, report=full_report)


@pytest.mark.parametrize("report_view", [ReportView, BlindReportView])
def test_a_long_output_is_cut_to_its_start_and_marked_as_cut(report_view: type) -> None:
    at_the_limit = "x" * MAX_OUTPUT_CHARS
    shown = report_view.from_report(
        report(result(stdout=at_the_limit), result(stdout=at_the_limit + "y"), result("z", True))
    )

    assert [(item.stdout, item.truncated) for item in shown.results] == [
        (at_the_limit, False),
        (at_the_limit, True),
        ("z", True),  # cut by the sandbox already
    ]
    assert MAX_OUTPUT_CHARS == 2000


def test_a_long_load_error_is_cut_to_its_start() -> None:
    shown = ReportView.from_report(report(load_error="SyntaxError: " + "x" * 5000))

    assert shown.load_error == "SyntaxError: " + "x" * (MAX_OUTPUT_CHARS - 13)
    assert shown.results == []


def test_a_message_as_long_as_a_test_result_can_hold_fits_a_report_in_a_prompt() -> None:
    longest = TestResult(
        test_id="sum",
        outcome="error",
        message="x" * 5000,  # a `TestResult` cuts it to MAX_MESSAGE_CHARS
        stdout="",
        truncated=False,
        duration_s=0,
    )

    assert len(ResultView.from_result(longest).message) == MAX_MESSAGE_CHARS == 2000


def test_the_cut_is_part_of_the_type_so_no_other_way_of_building_a_report_skips_it() -> None:
    fits = {"test_id": "sum", "outcome": "fail", "message": "", "stdout": "", "truncated": False}

    ResultView(**fits)
    with pytest.raises(ValidationError, match="string_too_long"):
        ResultView(**{**fits, "stdout": "x" * (MAX_OUTPUT_CHARS + 1)})
    with pytest.raises(ValidationError, match="string_too_long"):
        ResultView(**{**fits, "message": "x" * 2001})
    with pytest.raises(ValidationError, match="string_too_long"):
        ReportView(
            code_loaded=False,
            load_error="x" * (MAX_OUTPUT_CHARS + 1),
            results=[],
            end_reason="completed",
        )
    with pytest.raises(ValidationError, match="string_too_short"):
        ResultView(**{**fits, "test_id": ""})


# What an input needs to be one.


@pytest.mark.parametrize("view", [BlindReviseView, InViewReviseView])
def test_a_revise_input_needs_a_change_request_and_a_report(view: type) -> None:
    values = {"task": TASK, "plan": PLAN, "code": CODE}
    if view is InViewReviseView:
        values["tests"] = SUITE

    view(**values, change_requests=[REQUEST], reports=[SHOWN])
    with pytest.raises(ValidationError, match="too_short"):
        view(**values, change_requests=[], reports=[SHOWN])
    with pytest.raises(ValidationError, match="too_short"):
        view(**values, change_requests=[REQUEST], reports=[])


def test_a_change_request_input_with_the_code_in_view_needs_a_revision_and_a_report() -> None:
    values = {"task": TASK, "plan": None, "tests": SUITE, "change_requests": []}

    InViewChangeRequestView(**values, revisions=[CODE], reports=[SHOWN])
    with pytest.raises(ValidationError, match="too_short"):
        InViewChangeRequestView(**values, revisions=[], reports=[SHOWN])
    with pytest.raises(ValidationError, match="too_short"):
        InViewChangeRequestView(**values, revisions=[CODE], reports=[])


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_acceptance_criterion_or_blank_code_is_refused(blank: str) -> None:
    with pytest.raises(ValidationError):
        BlindTestsView(task=TASK, acceptance_criteria=[blank])
    with pytest.raises(ValidationError):
        InViewTestsView(task=TASK, plan=None, code=blank)
