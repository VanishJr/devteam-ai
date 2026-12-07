"""The contract types in `devteam.domain.models` validate and reject bad input."""

import inspect
from typing import get_type_hints

import pytest
from pydantic import ValidationError

from devteam.benchmark import public
from devteam.domain.models import (
    MAX_CHECK_CHARS,
    MAX_EXAMPLE_CHARS,
    MAX_HELD_BACK_CHECKS,
    MAX_MESSAGE_CHARS,
    MAX_NAME_CHARS,
    MAX_PARAMETER_CHARS,
    MAX_PARAMETERS,
    MAX_SPECIFICATION_CHARS,
    MAX_VISIBLE_EXAMPLES,
    AcceptanceDecision,
    ChangeRequest,
    CodeRevision,
    ExecutionReport,
    FailedTest,
    FunctionSignature,
    Plan,
    PublicTask,
    TaskSpec,
    TaskView,
    TestCase,
    TestDispute,
    TestResult,
    TestSuite,
)

# The handoffs a model writes; their JSON schema is the output schema of the call.
MODEL_WRITTEN = (Plan, CodeRevision, TestSuite, ChangeRequest, TestDispute)
HANDOFFS = (*MODEL_WRITTEN, ExecutionReport, AcceptanceDecision)


def passing_result(test_id: str = "t1") -> TestResult:
    return TestResult(
        test_id=test_id, outcome="pass", message="", stdout="", truncated=False, duration_s=0.01
    )


# --- execution types ---


def test_execution_types_accept_valid_input() -> None:
    case = TestCase(test_id="t1", source="assert add(1, 2) == 3")
    report = ExecutionReport(
        load_error=None,
        results=[passing_result(case.test_id)],
        end_reason="completed",
        duration_s=0.2,
        image="devteam-sandbox:0.1@sha256:abc",
    )

    assert case.expect_final_line is None
    assert report.results[0].outcome == "pass"


def test_test_result_rejects_an_unknown_outcome() -> None:
    with pytest.raises(ValidationError):
        TestResult(
            test_id="t1", outcome="skipped", message="", stdout="", truncated=False, duration_s=0
        )


def test_test_result_cuts_a_message_over_the_limit() -> None:
    result = TestResult(
        test_id="t1",
        outcome="error",
        message="x" * (MAX_MESSAGE_CHARS + 1),
        stdout="",
        truncated=False,
        duration_s=0,
    )

    assert len(result.message) == MAX_MESSAGE_CHARS


def test_execution_report_rejects_an_unknown_end_reason() -> None:
    with pytest.raises(ValidationError):
        ExecutionReport(load_error=None, results=[], end_reason="killed", duration_s=0, image="img")


@pytest.mark.parametrize("duration_s", [-1, float("inf"), float("nan")])
def test_execution_types_reject_a_duration_that_is_not_a_real_time(duration_s: float) -> None:
    with pytest.raises(ValidationError):
        ExecutionReport(
            load_error=None, results=[], end_reason="completed", duration_s=duration_s, image="i"
        )
    with pytest.raises(ValidationError):
        TestResult(
            test_id="t1",
            outcome="pass",
            message="",
            stdout="",
            truncated=False,
            duration_s=duration_s,
        )


def test_test_case_rejects_an_empty_id() -> None:
    with pytest.raises(ValidationError):
        TestCase(test_id="", source="assert True")


def test_contract_types_are_immutable() -> None:
    case = TestCase(test_id="t1", source="assert True")

    with pytest.raises(ValidationError):
        case.source = "assert False"


# --- public task data ---


def test_public_task_has_no_test_or_solution_field() -> None:
    assert set(PublicTask.model_fields) == {"task_id", "text", "signature"}
    assert set(FunctionSignature.model_fields) == {"name", "parameters"}


@pytest.mark.parametrize("hidden_field", ["tests", "test_list", "code", "solution", "marker"])
def test_public_task_rejects_a_record_with_a_hidden_field(hidden_field: str) -> None:
    record = {"task_id": 1, "text": "Add two numbers.", "signature": None, hidden_field: "x"}

    with pytest.raises(ValidationError):
        PublicTask(**record)


def test_public_task_accepts_a_signature_and_the_fallback_without_one() -> None:
    signature = FunctionSignature(name="add", parameters=["a", "b=0"])

    with_signature = PublicTask(task_id=1, text="Add two numbers.", signature=signature)
    fallback = PublicTask(task_id=1, text="Add two numbers.", signature=None)

    assert with_signature.signature.parameters == ["a", "b=0"]
    assert fallback.signature is None


@pytest.mark.parametrize("name", ["", "2fast", "my-func", "f(x)", "add\n"])
def test_function_signature_rejects_a_name_that_is_not_an_identifier(name: str) -> None:
    with pytest.raises(ValidationError):
        FunctionSignature(name=name, parameters=[])


@pytest.mark.parametrize(
    "parameters",
    [
        [],
        ["s", "n=2"],
        ["a: int = 0"],
        ["a", "/", "b", "*", "c"],
        ["*args", "**kwargs"],
        ["sep='#'"],
        ["s='\u00e9'"],
        ["t=(1,)"],
    ],
)
def test_function_signature_accepts_every_form_of_a_def_line(parameters: list[str]) -> None:
    assert FunctionSignature(name="f", parameters=parameters).parameters == parameters


def test_function_signature_accepts_a_soft_keyword_as_name() -> None:
    assert FunctionSignature(name="match", parameters=["s"]).name == "match"


@pytest.mark.parametrize("name", ["class", "def", "lambda", "None", "True", "__debug__"])
def test_function_signature_rejects_a_python_keyword_as_name(name: str) -> None:
    with pytest.raises(ValidationError):
        FunctionSignature(name=name, parameters=[])


@pytest.mark.parametrize(
    "parameters",
    [
        [""],  # no parameter at all
        ["a, b"],  # two parameters in one item
        ["a", "a"],  # the same name twice
        ["1x"],  # not a name
        ["*", "/"],  # markers in the wrong order
        ["a): pass\ndef g(b"],  # a second function
        ["a): pass; import os  #"],  # a statement in the body
        ["a) -> int: pass\n#"],  # a return annotation
        ["b", "a=1):\n    pass\n# anything"],  # a body of its own, the rest commented out
        ["a, /"],  # a parameter and a marker in one item
        ["*, a"],
        ["a,"],  # a trailing comma
        ["**kw,"],
        ["__debug__"],  # parses, but cannot be assigned
    ],
)
def test_function_signature_rejects_parameters_that_are_not_one_parameter_each(
    parameters: list[str],
) -> None:
    with pytest.raises(ValidationError):
        FunctionSignature(name="f", parameters=parameters)


def test_function_signature_limits_the_name_and_the_parameters() -> None:
    FunctionSignature(name="f" * MAX_NAME_CHARS, parameters=["x" * MAX_PARAMETER_CHARS])
    FunctionSignature(name="f", parameters=[f"p{i}" for i in range(MAX_PARAMETERS)])

    with pytest.raises(ValidationError):
        FunctionSignature(name="f" * (MAX_NAME_CHARS + 1), parameters=[])
    with pytest.raises(ValidationError):
        FunctionSignature(name="f", parameters=["x" * (MAX_PARAMETER_CHARS + 1)])
    with pytest.raises(ValidationError):
        FunctionSignature(name="f", parameters=[f"p{i}" for i in range(MAX_PARAMETERS + 1)])


def test_function_signature_reports_a_deeply_nested_default_as_invalid() -> None:
    with pytest.raises(ValidationError):
        FunctionSignature(name="f", parameters=["a=" + "-" * 10_000 + "1"])
    with pytest.raises(ValidationError):
        TaskSpec(
            specification="Add.",
            signature={"name": "f", "parameters": ["a=" + "(" * (MAX_PARAMETER_CHARS - 2)]},
        )


@pytest.mark.parametrize("task_id", ["17", True, 17.0, 0, -1])
def test_public_task_rejects_a_task_id_that_is_not_a_positive_integer(task_id: object) -> None:
    with pytest.raises(ValidationError):
        PublicTask(task_id=task_id, text="Add two numbers.", signature=None)


def test_public_task_reads_its_task_id_from_json() -> None:
    task = PublicTask.model_validate_json('{"task_id": 17, "text": "Add.", "signature": null}')

    assert task.task_id == 17


def test_public_loaders_match_the_contract() -> None:
    assert get_type_hints(public.load_public_task) == {"task_id": int, "return": PublicTask}
    assert get_type_hints(public.load_task_ids) == {
        "split": public.SplitName,
        "return": list[int],
    }
    assert list(inspect.signature(public.load_task_ids).parameters) == ["split"]


# --- task intake ---


def test_task_spec_accepts_a_specification_alone() -> None:
    spec = TaskSpec(specification="  Return the sum of two numbers.\n")

    assert spec.specification == "Return the sum of two numbers."
    assert spec.signature is None
    assert spec.visible_examples == []
    assert spec.held_back_checks == []


@pytest.mark.parametrize("specification", ["", "   \n\t"])
def test_task_spec_rejects_an_empty_specification(specification: str) -> None:
    with pytest.raises(ValidationError):
        TaskSpec(specification=specification)


@pytest.mark.parametrize("specification", ["\u200b\u2060\ufeff", "???", "-> ..."])
def test_task_spec_rejects_a_specification_without_a_letter_or_digit(specification: str) -> None:
    with pytest.raises(ValidationError):
        TaskSpec(specification=specification)


def test_task_spec_accepts_a_letter_outside_ascii() -> None:
    assert TaskSpec(specification="\u03a3").specification == "\u03a3"  # Greek capital sigma


def test_task_spec_rejects_an_oversized_specification() -> None:
    TaskSpec(specification="x" * MAX_SPECIFICATION_CHARS)

    with pytest.raises(ValidationError):
        TaskSpec(specification="x" * (MAX_SPECIFICATION_CHARS + 1))


def test_task_spec_keeps_held_back_checks_apart_from_visible_examples() -> None:
    spec = TaskSpec(
        specification="Return the sum of two numbers.",
        signature=FunctionSignature(name="add", parameters=["a", "b"]),
        visible_examples=["add(1, 2) == 3"],
        held_back_checks=["assert add(-1, 1) == 0"],
    )

    assert spec.visible_examples == ["add(1, 2) == 3"]
    assert spec.held_back_checks == ["assert add(-1, 1) == 0"]


@pytest.mark.parametrize(
    ("field", "max_items", "max_chars"),
    [
        ("visible_examples", MAX_VISIBLE_EXAMPLES, MAX_EXAMPLE_CHARS),
        ("held_back_checks", MAX_HELD_BACK_CHECKS, MAX_CHECK_CHARS),
    ],
)
def test_task_spec_limits_the_number_and_length_of_examples_and_checks(
    field: str, max_items: int, max_chars: int
) -> None:
    spec = "Return the sum of two numbers."
    TaskSpec(specification=spec, **{field: ["x" * max_chars] * max_items})

    with pytest.raises(ValidationError):
        TaskSpec(specification=spec, **{field: ["x"] * (max_items + 1)})
    with pytest.raises(ValidationError):
        TaskSpec(specification=spec, **{field: ["x" * (max_chars + 1)]})


@pytest.mark.parametrize("field", ["visible_examples", "held_back_checks"])
def test_task_spec_rejects_a_blank_example_or_check(field: str) -> None:
    with pytest.raises(ValidationError):
        TaskSpec(specification="Return the sum of two numbers.", **{field: [" \n"]})


def test_task_spec_keeps_the_indentation_of_a_check() -> None:
    check = "for a in range(3):\n    assert add(a, 0) == a\n"

    assert TaskSpec(specification="Add.", held_back_checks=[check]).held_back_checks == [check]


# --- the task as agents receive it ---


def test_task_view_has_no_field_for_held_back_checks() -> None:
    assert set(TaskView.model_fields) == {"text", "signature", "visible_examples"}

    with pytest.raises(ValidationError):
        TaskView(text="Add.", signature=None, held_back_checks=["assert add(1, 1) == 2"])


def test_task_view_of_a_user_task_leaves_out_the_held_back_checks() -> None:
    spec = TaskSpec(
        specification="Return the sum of two numbers.",
        signature=FunctionSignature(name="add", parameters=["a", "b"]),
        visible_examples=["add(1, 2) == 3"],
        held_back_checks=["assert add(-7, 7) == 0"],
    )

    view = TaskView.from_spec(spec)

    assert view.text == spec.specification
    assert view.signature == spec.signature
    assert view.visible_examples == ["add(1, 2) == 3"]
    assert "add(-7, 7)" not in view.model_dump_json()


def test_task_view_of_a_benchmark_task_has_no_task_id() -> None:
    signature = FunctionSignature(name="add", parameters=["a", "b"])
    task = PublicTask(task_id=917, text="Add two numbers.", signature=signature)

    view = TaskView.from_public_task(task)

    assert view == TaskView(text="Add two numbers.", signature=signature)
    assert "917" not in view.model_dump_json()


# --- handoffs between roles ---


def test_handoffs_accept_valid_content() -> None:
    plan = Plan(steps=["Add a and b."], acceptance_criteria=["add(1, 2) returns 3"])
    revision = CodeRevision(code="def add(a, b):\n    return a + b\n")
    suite = TestSuite(tests=[TestCase(test_id="t1", source="assert add(1, 2) == 3")])
    change = ChangeRequest(
        failed_tests=[FailedTest(test_id="t1", expected="3", actual="-1")],
        what_to_change="Add the numbers instead of subtracting them.",
    )
    dispute = TestDispute(test_id="t1", reason="The task says nothing about negative numbers.")
    decision = AcceptanceDecision(approved=True, revision=2, reason="All checks pass.")

    assert plan.acceptance_criteria == ["add(1, 2) returns 3"]
    assert revision.code.startswith("def add")
    assert [test.test_id for test in suite.tests] == ["t1"]
    assert change.failed_tests[0].actual == "-1"
    assert dispute.test_id == "t1"
    assert decision.approved is True


@pytest.mark.parametrize("handoff", HANDOFFS, ids=lambda t: t.__name__)
def test_handoffs_are_immutable_and_reject_unknown_fields(handoff: type) -> None:
    assert handoff.model_config["frozen"] is True
    assert handoff.model_config["extra"] == "forbid"


@pytest.mark.parametrize("handoff", MODEL_WRITTEN, ids=lambda t: t.__name__)
def test_model_written_handoffs_have_no_dict_field(handoff: type) -> None:
    def objects(node: object) -> list[dict]:
        if isinstance(node, list):
            return [found for item in node for found in objects(item)]
        if not isinstance(node, dict):
            return []
        own = [node] if node.get("type") == "object" else []
        return own + [found for value in node.values() for found in objects(value)]

    for schema in objects(handoff.model_json_schema()):
        assert schema.get("properties"), f"an object without fields in {handoff.__name__}"
        assert schema.get("additionalProperties") is False


@pytest.mark.parametrize(
    "content",
    [
        {"steps": [], "acceptance_criteria": ["returns 3"]},
        {"steps": ["Add."], "acceptance_criteria": []},
        {"steps": [" "], "acceptance_criteria": ["returns 3"]},
        {"steps": ["Add."], "acceptance_criteria": ["\n"]},
        {"steps": ["Add."]},
    ],
)
def test_plan_rejects_a_missing_or_blank_part(content: dict) -> None:
    with pytest.raises(ValidationError):
        Plan(**content)


def test_code_revision_rejects_blank_code_and_keeps_code_unchanged() -> None:
    code = "\n\ndef add(a, b):\n    return a + b\n"

    assert CodeRevision(code=code).code == code
    with pytest.raises(ValidationError):
        CodeRevision(code=" \n\t")


def test_test_suite_rejects_no_tests_and_two_tests_with_one_id() -> None:
    test = TestCase(test_id="t1", source="assert add(1, 2) == 3")

    with pytest.raises(ValidationError):
        TestSuite(tests=[])
    with pytest.raises(ValidationError):
        TestSuite(tests=[test, test])


@pytest.mark.parametrize("source", ["", " \n\t"])
def test_test_suite_rejects_a_test_that_checks_nothing(source: str) -> None:
    with pytest.raises(ValidationError):
        TestSuite(tests=[TestCase(test_id="t1", source=source)])


def test_change_request_may_list_no_test_when_the_code_did_not_load() -> None:
    change = ChangeRequest(failed_tests=[], what_to_change="Fix the syntax error in line 2.")

    assert change.failed_tests == []


def test_change_request_rejects_a_blank_instruction_and_a_test_listed_twice() -> None:
    failure = FailedTest(test_id="t1", expected="3", actual="-1")

    with pytest.raises(ValidationError):
        ChangeRequest(failed_tests=[failure], what_to_change="  ")
    with pytest.raises(ValidationError):
        ChangeRequest(failed_tests=[failure, failure], what_to_change="Add, do not subtract.")
    with pytest.raises(ValidationError):
        FailedTest(test_id="", expected="3", actual="-1")


@pytest.mark.parametrize(("test_id", "reason"), [("", "Contradicts the task."), ("t1", " ")])
def test_test_dispute_needs_a_test_id_and_a_reason(test_id: str, reason: str) -> None:
    with pytest.raises(ValidationError):
        TestDispute(test_id=test_id, reason=reason)


@pytest.mark.parametrize(
    "content",
    [
        {"approved": "yes", "revision": 1, "reason": "Looks right."},
        {"approved": 1, "revision": 1, "reason": "Looks right."},
        {"approved": True, "revision": "1", "reason": "Looks right."},
        {"approved": True, "revision": 0, "reason": "Looks right."},
        {"approved": True, "revision": 1, "reason": ""},
    ],
)
def test_acceptance_decision_rejects_loose_values_and_a_missing_reason(content: dict) -> None:
    with pytest.raises(ValidationError):
        AcceptanceDecision(**content)
