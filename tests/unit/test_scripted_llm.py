"""The scripted LLM replays a session in order, reports usage and fails loudly."""

import inspect
import json
from pathlib import Path
from typing import get_type_hints

import pytest
from pydantic import ValidationError

from devteam.llm.budget import InputTokenCounter
from devteam.llm.client import LLMClient, LLMRequest, LLMResponse, RequestPart, TokenUsage
from devteam.llm.fake import (
    ScriptedCall,
    ScriptedLLM,
    ScriptedSessionError,
    Session,
    SessionStep,
    load_session,
)
from devteam.llm.gateway import ProviderError, TransientProviderError


def request(role: str = "coder", call_kind: str = "code", **changes: object) -> LLMRequest:
    fields = {
        "role": role,
        "call_kind": call_kind,
        "prompt_version": "v1",
        "parts": [
            RequestPart(origin="template", text="Write the function."),
            RequestPart(origin="task_field", text="Return the sum of two numbers."),
        ],
        "output_schema": None,
    }
    return LLMRequest(**(fields | changes))


def step(role: str = "coder", call_kind: str = "code", **changes: object) -> SessionStep:
    fields = {
        "role": role,
        "call_kind": call_kind,
        "text": "def add(a, b): return a + b",
        "usage": TokenUsage(input_tokens=50, output_tokens=12),
    }
    return SessionStep(**(fields | changes))


def scripted(*steps: SessionStep) -> ScriptedLLM:
    return ScriptedLLM(Session(steps=list(steps)))


# A session as it is written in a fixture file.
SESSION_FILE = {
    "format": 1,
    "note": "two calls, written by hand",
    "model_id": "recorded-model",
    "steps": [
        {
            "role": "planner",
            "call_kind": "plan",
            "prompt_version": "v1",
            "text": "1. Add the numbers.",
            "usage": {"input_tokens": 300, "output_tokens": 40, "cached_input_tokens": 100},
            "stop": "end",
        },
        {
            "role": "coder",
            "call_kind": "code",
            "text": "def add(a, b): return a + b",
            "usage": {"input_tokens": 350, "output_tokens": 20},
        },
    ],
}


def write_session(folder: Path, content: dict) -> Path:
    path = folder / "session.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


# --- replay in order, with usage ---------------------------------------------------------


def test_scripted_llm_replays_the_steps_in_order() -> None:
    llm = scripted(
        step("planner", "plan", text="1. Add the numbers."),
        step("coder", "code", text="def add(a, b): return a + b"),
    )

    first = llm.complete(request("planner", "plan"), max_output_tokens=1000)
    second = llm.complete(request("coder", "code"), max_output_tokens=1000)

    assert (first.text, second.text) == ("1. Add the numbers.", "def add(a, b): return a + b")


def test_scripted_llm_reports_the_usage_of_each_step() -> None:
    usage = TokenUsage(input_tokens=300, output_tokens=40, cached_input_tokens=100)
    llm = scripted(step(usage=usage), step())

    assert llm.complete(request(), max_output_tokens=1000).usage == usage
    assert llm.complete(request(), max_output_tokens=1000).usage == TokenUsage(
        input_tokens=50, output_tokens=12, cached_input_tokens=0
    )


def test_scripted_llm_returns_a_complete_response_like_an_adapter() -> None:
    llm = ScriptedLLM(Session(model_id="recorded-model", steps=[step(stop="max_tokens")]))

    response = llm.complete(request(), max_output_tokens=1000)

    assert isinstance(response, LLMResponse)
    assert (response.model_id, response.stop) == ("recorded-model", "max_tokens")


def test_scripted_llm_has_the_signature_of_the_client_protocol() -> None:
    assert inspect.signature(ScriptedLLM.complete) == inspect.signature(LLMClient.complete)
    assert get_type_hints(ScriptedLLM.complete) == get_type_hints(LLMClient.complete)


# --- counting input tokens (for the budget, B-14) ---------------------------------------


def test_scripted_llm_has_the_signature_of_the_counter_protocol() -> None:
    method, protocol = ScriptedLLM.count_input_tokens, InputTokenCounter.count_input_tokens
    assert inspect.signature(method) == inspect.signature(protocol)
    assert get_type_hints(method) == get_type_hints(protocol)


@pytest.mark.parametrize(
    ("texts", "tokens"),
    [(["abcd"], 1), (["abcd", "e"], 2), (["12345678"], 2), (["x" * 49], 13), ([""], 0)],
)
def test_scripted_llm_counts_one_token_per_four_characters_rounded_up(
    texts: list[str], tokens: int
) -> None:
    parts = [RequestPart(origin="template", text=text) for text in texts]

    assert scripted().count_input_tokens(request(parts=parts)) == tokens


def test_counting_uses_no_step_and_is_not_a_call() -> None:
    llm = scripted(step(text="first"))

    llm.count_input_tokens(request())
    llm.count_input_tokens(request())

    assert llm.counted == [request(), request()]
    assert (llm.calls, llm.steps_left) == ([], 1)
    assert llm.complete(request(), max_output_tokens=1000).text == "first"


def test_steps_left_counts_down_to_zero() -> None:
    llm = scripted(step(), step())

    assert llm.steps_left == 2
    llm.complete(request(), max_output_tokens=1000)
    llm.complete(request(), max_output_tokens=1000)
    assert llm.steps_left == 0


# --- remembered requests -----------------------------------------------------------------


def test_scripted_llm_remembers_every_request_and_its_limit() -> None:
    llm = scripted(step("planner", "plan"), step("coder", "code"))
    plan_request, code_request = request("planner", "plan"), request("coder", "code")

    llm.complete(plan_request, max_output_tokens=900)
    llm.complete(code_request, max_output_tokens=800)

    assert llm.calls == [
        ScriptedCall(request=plan_request, max_output_tokens=900),
        ScriptedCall(request=code_request, max_output_tokens=800),
    ]


def test_a_test_can_check_what_one_role_was_shown() -> None:
    llm = scripted(step("coder", "code"), step("tester", "tests"))
    tester_parts = [
        RequestPart(origin="template", text="Write tests."),
        RequestPart(origin="task_field", text="Return the sum of two numbers."),
    ]

    llm.complete(request("coder", "code"), max_output_tokens=1000)
    llm.complete(request("tester", "tests", parts=tester_parts), max_output_tokens=1000)

    shown = [call.request.parts for call in llm.calls if call.request.role == "tester"]
    assert shown == [tester_parts]
    assert all(part.origin != "model_output" for part in shown[0])


# --- loud failures -----------------------------------------------------------------------


def test_scripted_llm_fails_loudly_when_the_session_is_over() -> None:
    llm = scripted(step())
    llm.complete(request(), max_output_tokens=1000)

    with pytest.raises(ScriptedSessionError, match=r"1 step\(s\) but call 2 .* tester/tests"):
        llm.complete(request("tester", "tests"), max_output_tokens=1000)


@pytest.mark.parametrize(
    ("role", "call_kind"),
    [("tester", "code"), ("coder", "repair")],
)
def test_scripted_llm_rejects_a_request_for_another_role_or_kind(role: str, call_kind: str) -> None:
    llm = scripted(step("coder", "code"))

    with pytest.raises(ScriptedSessionError, match=f"coder/code .* {role}/{call_kind}"):
        llm.complete(request(role, call_kind), max_output_tokens=1000)


def test_scripted_llm_rejects_a_request_with_another_prompt_version() -> None:
    llm = scripted(step(prompt_version="v1"))

    with pytest.raises(ScriptedSessionError, match="'v1' .* 'v2': record the session again"):
        llm.complete(request(prompt_version="v2"), max_output_tokens=1000)


def test_a_step_without_prompt_version_answers_any_version() -> None:
    llm = scripted(step())

    assert llm.complete(request(prompt_version="v7"), max_output_tokens=1000).text


def test_scripted_llm_rejects_a_step_larger_than_the_response_limit() -> None:
    llm = scripted(step(usage=TokenUsage(input_tokens=50, output_tokens=12)))

    with pytest.raises(ScriptedSessionError, match="12 output tokens .* only 11"):
        llm.complete(request(), max_output_tokens=11)

    assert llm.complete(request(), max_output_tokens=12).usage.output_tokens == 12


def test_a_rejected_call_is_not_recorded_and_does_not_use_up_a_step() -> None:
    llm = scripted(step("coder", "code"))

    with pytest.raises(ScriptedSessionError):
        llm.complete(request("tester", "tests"), max_output_tokens=1000)

    assert llm.calls == []
    assert llm.steps_left == 1


def test_clearing_the_remembered_calls_does_not_rewind_the_session() -> None:
    llm = scripted(step(text="first"), step(text="second"))

    llm.complete(request(), max_output_tokens=1000)
    llm.calls.clear()

    assert llm.complete(request(), max_output_tokens=1000).text == "second"
    assert llm.steps_left == 0


# --- error steps -------------------------------------------------------------------------


def test_a_transient_error_step_raises_a_transient_provider_error() -> None:
    llm = scripted(SessionStep(role="coder", call_kind="code", error="transient"))

    with pytest.raises(TransientProviderError, match="step 1"):
        llm.complete(request(), max_output_tokens=1000)

    assert len(llm.calls) == 1


def test_a_fatal_error_step_raises_a_provider_error_that_is_not_transient() -> None:
    llm = scripted(SessionStep(role="coder", call_kind="code", error="fatal"))

    with pytest.raises(ProviderError) as raised:
        llm.complete(request(), max_output_tokens=1000)

    assert not isinstance(raised.value, TransientProviderError)


# --- the session format ------------------------------------------------------------------


def test_a_session_file_is_loaded_and_replayed(tmp_path: Path) -> None:
    llm = ScriptedLLM.from_file(write_session(tmp_path, SESSION_FILE))

    plan = llm.complete(request("planner", "plan"), max_output_tokens=1000)
    code = llm.complete(request("coder", "code"), max_output_tokens=1000)

    assert plan == LLMResponse(
        text="1. Add the numbers.",
        usage=TokenUsage(input_tokens=300, output_tokens=40, cached_input_tokens=100),
        model_id="recorded-model",
        stop="end",
    )
    assert (code.text, code.stop) == ("def add(a, b): return a + b", "end")
    assert llm.steps_left == 0


def test_a_session_written_out_as_json_loads_back_unchanged(tmp_path: Path) -> None:
    session = Session(steps=[step(), SessionStep(role="coder", call_kind="code", error="fatal")])
    path = tmp_path / "session.json"

    path.write_text(session.model_dump_json(), encoding="utf-8")

    assert load_session(path) == session


def test_cached_tokens_cannot_exceed_the_input_tokens() -> None:
    step(usage=TokenUsage(input_tokens=100, output_tokens=5, cached_input_tokens=100))

    with pytest.raises(ValidationError, match="cached_input_tokens is a part of input_tokens"):
        step(usage=TokenUsage(input_tokens=100, output_tokens=5, cached_input_tokens=101))


@pytest.mark.parametrize(
    "fields",
    [
        {"text": "def f(): ..."},  # a response without usage
        {"usage": TokenUsage(input_tokens=1, output_tokens=1)},  # a response without text
        {},  # neither a response nor an error
        {"error": "transient", "text": "def f(): ..."},  # both
        {"error": "timeout"},  # an unknown kind of error
    ],
)
def test_a_step_is_either_a_response_or_an_error(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SessionStep(role="coder", call_kind="code", **fields)


@pytest.mark.parametrize("field", ["role", "call_kind", "prompt_version"])
def test_a_step_rejects_an_empty_role_kind_or_prompt_version(field: str) -> None:
    with pytest.raises(ValidationError):
        step(**{field: ""})


@pytest.mark.parametrize(
    "change",
    [
        {"format": 2},  # a format this code does not know
        {"model_id": ""},
        {"sesion_note": "a misspelled field"},
        {"steps": [SESSION_FILE["steps"][0] | {"stop": "length"}]},  # not a stop of the contract
        {"steps": [SESSION_FILE["steps"][0] | {"usage": {"input_tokens": -1, "output_tokens": 1}}]},
    ],
)
def test_an_invalid_session_file_is_rejected_with_its_path(
    tmp_path: Path, change: dict[str, object]
) -> None:
    path = write_session(tmp_path, SESSION_FILE | change)

    with pytest.raises(ScriptedSessionError, match="session.json is not a valid session"):
        load_session(path)


def test_a_session_file_that_is_not_utf8_is_rejected_with_its_path(tmp_path: Path) -> None:
    path = tmp_path / "session.json"
    path.write_text(json.dumps(SESSION_FILE), encoding="utf-16")

    with pytest.raises(ScriptedSessionError, match="session.json is not a valid session"):
        load_session(path)
