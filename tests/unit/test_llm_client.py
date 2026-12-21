"""The LLM client types in `devteam.llm.client` validate and reject bad input."""

import inspect
from typing import get_args, get_type_hints

import pytest
from pydantic import ValidationError

from devteam.llm.client import (
    LLMClient,
    LLMRequest,
    LLMResponse,
    RequestPart,
    TokenUsage,
)

# The five templates of protocol section 3, the dispute step and the repair call
# (docs/implementation-plan.md, section 4.4).
CALL_KINDS = ["plan", "code", "tests", "change_request", "revise", "dispute", "repair"]


def request(**changes: object) -> LLMRequest:
    fields = {
        "role": "coder",
        "call_kind": "code",
        "prompt_version": "v1",
        "parts": [
            RequestPart(origin="template", text="Write the function."),
            RequestPart(origin="task_field", text="Return the sum of two numbers."),
        ],
        "output_schema": None,
    }
    return LLMRequest(**(fields | changes))


def test_llm_request_accepts_parts_tagged_by_origin() -> None:
    assert [part.origin for part in request().parts] == ["template", "task_field"]


def test_request_part_rejects_an_unknown_origin() -> None:
    with pytest.raises(ValidationError):
        RequestPart(origin="hidden_test", text="assert add(1, 2) == 3")


@pytest.mark.parametrize("call_kind", CALL_KINDS)
def test_llm_request_accepts_every_call_kind_of_the_protocol(call_kind: str) -> None:
    assert request(call_kind=call_kind).call_kind == call_kind


def test_llm_request_has_no_call_kind_beyond_the_contract() -> None:
    assert list(get_args(LLMRequest.model_fields["call_kind"].annotation)) == CALL_KINDS


@pytest.mark.parametrize(
    "changes",
    [{"role": "scorer"}, {"call_kind": "score"}, {"prompt_version": ""}],
)
def test_llm_request_rejects_bad_input(changes: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        request(**changes)


def test_token_usage_defaults_to_no_cached_tokens() -> None:
    assert TokenUsage(input_tokens=10, output_tokens=5).cached_input_tokens == 0


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens", "cached_input_tokens"])
def test_token_usage_rejects_negative_counts(field: str) -> None:
    counts = {"input_tokens": 10, "output_tokens": 5, "cached_input_tokens": 0} | {field: -1}

    with pytest.raises(ValidationError):
        TokenUsage(**counts)


def test_llm_response_rejects_an_unknown_stop_reason() -> None:
    usage = TokenUsage(input_tokens=10, output_tokens=5)

    LLMResponse(text="def add(a, b): ...", usage=usage, model_id="model-x", stop="end")
    with pytest.raises(ValidationError):
        LLMResponse(text="", usage=usage, model_id="model-x", stop="length")


def test_llm_client_complete_matches_the_contract() -> None:
    assert list(inspect.signature(LLMClient.complete).parameters) == [
        "self",
        "request",
        "max_output_tokens",
    ]
    assert get_type_hints(LLMClient.complete) == {
        "request": LLMRequest,
        "max_output_tokens": int,
        "return": LLMResponse,
    }
