"""The seam between the engine and the roles of the loop (backlog B-22).

The protocols in `devteam.orchestrator.roles` say which input type each call takes. The
blind tester takes only the types that have no field for the code.
"""

import dataclasses
from typing import get_type_hints

import pytest

from devteam.domain.models import ChangeRequest, CodeRevision, Plan, TestSuite
from devteam.domain.views import (
    BlindChangeRequestView,
    BlindReviseView,
    BlindTestsView,
    CodeView,
    InViewChangeRequestView,
    InViewReviseView,
    InViewTestsView,
    PlanView,
)
from devteam.orchestrator.roles import (
    BlindTestAuthor,
    LoopCodeAuthor,
    LoopRoles,
    ModelCall,
    PlanAuthor,
)


@pytest.mark.parametrize(
    ("method", "view", "handoff"),
    [
        (PlanAuthor.write_plan, PlanView, Plan),
        (LoopCodeAuthor.write_first_revision, CodeView, CodeRevision),
        (LoopCodeAuthor.revise, BlindReviseView | InViewReviseView, CodeRevision),
        (LoopCodeAuthor.write_tests_in_view, InViewTestsView, TestSuite),
        (LoopCodeAuthor.request_change_in_view, InViewChangeRequestView, ChangeRequest),
        (BlindTestAuthor.write_tests, BlindTestsView, TestSuite),
        (BlindTestAuthor.request_change, BlindChangeRequestView, ChangeRequest),
    ],
)
def test_each_call_takes_the_input_type_of_its_cell_and_returns_its_handoff(
    method: object, view: object, handoff: type
) -> None:
    assert get_type_hints(method) == {"view": view, "call_model": ModelCall, "return": handoff}


def test_the_tester_has_no_call_that_takes_an_input_with_the_code() -> None:
    blind = {BlindTestsView, BlindChangeRequestView}
    calls = [BlindTestAuthor.write_tests, BlindTestAuthor.request_change]

    assert {get_type_hints(call)["view"] for call in calls} == blind


def test_the_two_test_authors_share_no_method_name() -> None:
    # A code author put in the tester's place by mistake fails at its first call.
    def calls(role: type) -> set[str]:
        return {name for name in vars(role) if not name.startswith("_")}

    assert calls(BlindTestAuthor) == {"write_tests", "request_change"}
    assert calls(BlindTestAuthor).isdisjoint(calls(LoopCodeAuthor))


def test_the_loop_has_a_planner_a_tester_and_the_code_author_under_its_two_names() -> None:
    assert [field.name for field in dataclasses.fields(LoopRoles)] == [
        "planner",
        "coder",
        "single",
        "tester",
    ]
