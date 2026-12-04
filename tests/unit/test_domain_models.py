"""The contract types in `devteam.domain.models` validate and reject bad input."""

import inspect
from typing import get_type_hints

import pytest
from pydantic import ValidationError

from devteam.benchmark import public
from devteam.domain.models import (
    MAX_MESSAGE_CHARS,
    MAX_SPECIFICATION_CHARS,
    ExecutionReport,
    FunctionSignature,
    PublicTask,
    TaskSpec,
    TestCase,
    TestResult,
)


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
