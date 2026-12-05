"""The gateway passes every call to its client, and retries only transient errors."""

import inspect
from typing import get_type_hints

import pytest

from devteam.llm.client import LLMClient, LLMRequest, RequestPart, TokenUsage
from devteam.llm.fake import ScriptedLLM, ScriptedSessionError, Session, SessionStep
from devteam.llm.gateway import (
    Gateway,
    ProviderError,
    ProviderUnavailableError,
    TransientProviderError,
)

REQUEST = LLMRequest(
    role="coder",
    call_kind="code",
    prompt_version="v1",
    parts=[
        RequestPart(origin="template", text="Write the function."),
        RequestPart(origin="task_field", text="Return the sum of two numbers."),
    ],
    output_schema=None,
)


def reply(**changes: object) -> SessionStep:
    fields = {
        "role": "coder",
        "call_kind": "code",
        "text": "def add(a, b): return a + b",
        "usage": TokenUsage(input_tokens=50, output_tokens=12),
    }
    return SessionStep(**(fields | changes))


def failure(kind: str) -> SessionStep:
    return SessionStep(role="coder", call_kind="code", error=kind)


class Setup:
    """A gateway in front of a scripted LLM, with a sleep that only records the pauses."""

    def __init__(self, *steps: SessionStep, **gateway_options: object) -> None:
        self.llm = ScriptedLLM(Session(steps=list(steps)))
        self.pauses: list[float] = []
        self.gateway = Gateway(self.llm, sleep=self.pauses.append, **gateway_options)


# --- one point for every call ------------------------------------------------------------


def test_gateway_has_the_signature_of_the_client_protocol() -> None:
    assert inspect.signature(Gateway.complete) == inspect.signature(LLMClient.complete)
    assert get_type_hints(Gateway.complete) == get_type_hints(LLMClient.complete)


def test_gateway_passes_the_request_and_the_limit_to_its_client_unchanged() -> None:
    setup = Setup(reply())

    setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert [(call.request, call.max_output_tokens) for call in setup.llm.calls] == [(REQUEST, 700)]


def test_gateway_returns_the_response_and_the_usage_of_its_client() -> None:
    usage = TokenUsage(input_tokens=300, output_tokens=40, cached_input_tokens=100)
    setup = Setup(reply(text="def add(a, b): return a + b", usage=usage))

    response = setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert (response.text, response.usage) == ("def add(a, b): return a + b", usage)
    assert (response.model_id, response.stop) == ("scripted-llm", "end")
    assert setup.pauses == []


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_a_refusal_and_a_cut_off_response_are_returned_and_not_repeated(stop: str) -> None:
    setup = Setup(reply(stop=stop))

    assert setup.gateway.complete(REQUEST, max_output_tokens=700).stop == stop
    assert len(setup.llm.calls) == 1


@pytest.mark.parametrize("limit", [0, -5])
def test_gateway_rejects_a_response_limit_below_one_token(limit: int) -> None:
    setup = Setup(reply())

    with pytest.raises(ValueError, match="max_output_tokens must be at least 1"):
        setup.gateway.complete(REQUEST, max_output_tokens=limit)

    assert setup.llm.calls == []


# --- retries -----------------------------------------------------------------------------


def test_a_transient_error_is_retried_until_the_provider_answers() -> None:
    setup = Setup(failure("transient"), failure("transient"), reply(text="def add(): ..."))

    response = setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert response.text == "def add(): ..."
    assert [(call.request, call.max_output_tokens) for call in setup.llm.calls] == [
        (REQUEST, 700)
    ] * 3


def test_the_pause_doubles_after_every_failed_attempt() -> None:
    setup = Setup(
        failure("transient"),
        failure("transient"),
        failure("transient"),
        reply(),
        max_attempts=4,
        first_pause_s=0.5,
    )

    setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert setup.pauses == [0.5, 1.0, 2.0]


def test_gateway_gives_up_after_the_last_attempt() -> None:
    setup = Setup(failure("transient"), failure("transient"), reply(), max_attempts=2)

    with pytest.raises(
        ProviderUnavailableError, match=r"still fails after 2 attempt\(s\)"
    ) as raised:
        setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert isinstance(raised.value.__cause__, TransientProviderError)
    assert len(setup.llm.calls) == 2
    assert setup.pauses == [2.0]  # one pause between the two attempts, none after the last


def test_gateway_makes_three_attempts_by_default() -> None:
    setup = Setup(failure("transient"), failure("transient"), failure("transient"), reply())

    with pytest.raises(ProviderUnavailableError):
        setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert len(setup.llm.calls) == 3
    assert setup.pauses == [2.0, 4.0]


def test_a_fatal_provider_error_is_raised_at_once() -> None:
    setup = Setup(failure("fatal"), reply())

    with pytest.raises(ProviderError, match="scripted fatal error") as raised:
        setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert len(setup.llm.calls) == 1
    assert setup.pauses == []
    # An outage and a rejected call must stay apart: only the outage voids a run.
    assert not isinstance(raised.value, ProviderUnavailableError)
    assert not issubclass(ProviderUnavailableError, TransientProviderError)


def test_an_error_that_is_not_a_provider_error_is_not_retried() -> None:
    setup = Setup()  # an empty session: the first call already does not fit

    with pytest.raises(ScriptedSessionError):
        setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert setup.pauses == []


@pytest.mark.parametrize(
    "options",
    [
        {"max_attempts": 0},
        {"max_attempts": float("inf")},
        {"max_attempts": float("nan")},
        {"first_pause_s": -1.0},
        {"first_pause_s": float("inf")},
        {"first_pause_s": float("nan")},
    ],
)
def test_gateway_rejects_retry_settings_that_make_no_sense(options: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="must be a finite number"):
        Setup(**options)


def test_a_fractional_number_of_attempts_cannot_make_the_gateway_retry_forever() -> None:
    setup = Setup(*[failure("transient")] * 5, max_attempts=2.5)

    with pytest.raises(ProviderUnavailableError):
        setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert len(setup.llm.calls) == 3
