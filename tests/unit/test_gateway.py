"""The gateway passes every call to its client, and retries only transient errors."""

import inspect
from typing import get_type_hints

import pytest

from devteam.llm.call_log import CallLog, ResumeMismatchError, RunKey, read_calls
from devteam.llm.client import LLMClient, LLMRequest, RequestPart, TokenUsage
from devteam.llm.fake import ScriptedLLM, ScriptedSessionError, Session, SessionStep
from devteam.llm.gateway import (
    Gateway,
    ProviderError,
    ProviderUnavailableError,
    TransientProviderError,
)
from devteam.storage import db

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


RUN = RunKey(sweep_id="sweep-1", task_id="11", variant="single-oneshot", repetition=1)
PARAMETERS = {"provider": "scripted", "model": "scripted-llm", "effort": "medium"}


_OPEN: list = []  # connections opened by a test, closed after it


@pytest.fixture(autouse=True)
def close_connections():
    yield
    while _OPEN:
        _OPEN.pop().close()


def migrated(path) -> object:
    conn = db.connect(path)
    db.migrate(conn)
    _OPEN.append(conn)
    return conn


class Setup:
    """A gateway in front of a scripted LLM, with a sleep that only records the pauses.

    The call log lives in a database in memory unless a connection is given.
    """

    def __init__(
        self, *steps: SessionStep, conn=None, run: RunKey = RUN, **gateway_options: object
    ) -> None:
        self.conn = migrated(":memory:") if conn is None else conn
        self.llm = ScriptedLLM(Session(steps=list(steps)))
        self.pauses: list[float] = []
        self.log = CallLog(self.conn, run, PARAMETERS)
        self.gateway = Gateway(self.llm, self.log, sleep=self.pauses.append, **gateway_options)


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


@pytest.mark.parametrize("limit", [700.0, 700.5, float("nan"), True])
def test_gateway_rejects_a_response_limit_that_is_not_an_int_before_any_call(limit) -> None:
    setup = Setup(reply())

    with pytest.raises(TypeError, match="max_output_tokens must be an int"):
        setup.gateway.complete(REQUEST, max_output_tokens=limit)

    assert setup.llm.calls == []  # nothing paid that the log could not store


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


# --- call log: every attempt, reuse, resume (B-15) -----------------------------------------


def ask(question: str) -> LLMRequest:
    """A request of the coder that differs from REQUEST only in its template part."""
    return REQUEST.model_copy(update={"parts": [RequestPart(origin="template", text=question)]})


def test_every_attempt_is_written_to_the_call_log() -> None:
    setup = Setup(failure("transient"), reply(text="def add(a, b): return a + b"))

    response = setup.gateway.complete(REQUEST, max_output_tokens=700)

    calls = read_calls(setup.conn, RUN.sweep_id)
    assert [(c.step, c.attempt, c.outcome) for c in calls] == [
        (1, 1, "transient_error"),
        (1, 2, "response"),
    ]
    assert calls[0].response is None
    assert calls[0].error == "TransientProviderError: scripted transient error in step 1"
    assert calls[1].response == response
    for call in calls:
        assert (call.run, call.request, call.max_output_tokens) == (RUN, REQUEST, 700)
        assert call.parameters == PARAMETERS
    assert setup.gateway.last_call_id == calls[1].call_id


def test_a_fatal_error_and_an_outage_are_written_before_they_are_raised() -> None:
    fatal = Setup(failure("fatal"))
    outage = Setup(failure("transient"), failure("transient"), max_attempts=2)

    with pytest.raises(ProviderError):
        fatal.gateway.complete(REQUEST, max_output_tokens=700)
    with pytest.raises(ProviderUnavailableError):
        outage.gateway.complete(REQUEST, max_output_tokens=700)

    assert [c.outcome for c in read_calls(fatal.conn, RUN.sweep_id)] == ["fatal_error"]
    assert [c.outcome for c in read_calls(outage.conn, RUN.sweep_id)] == ["transient_error"] * 2
    assert fatal.gateway.last_call_id is outage.gateway.last_call_id is None


def test_any_other_error_of_the_client_is_written_as_a_fatal_error_and_raised() -> None:
    setup = Setup()  # the scripted LLM refuses the call, as a buggy adapter might after paying

    with pytest.raises(ScriptedSessionError):
        setup.gateway.complete(REQUEST, max_output_tokens=700)

    [call] = read_calls(setup.conn, RUN.sweep_id)
    assert call.outcome == "fatal_error"
    assert call.error.startswith("ScriptedSessionError: the session has 0 step(s)")
    assert setup.pauses == []


def test_last_call_id_is_cleared_when_a_call_fails() -> None:
    setup = Setup(reply(), failure("fatal"))
    setup.gateway.complete(REQUEST, max_output_tokens=700)
    assert setup.gateway.last_call_id is not None

    with pytest.raises(ProviderError):
        setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert setup.gateway.last_call_id is None  # not the id of the previous step


def test_two_repetitions_with_identical_prompts_make_two_provider_calls(tmp_path) -> None:
    conn = migrated(tmp_path / "devteam.db")
    second_run = RunKey(**(RUN.model_dump() | {"repetition": 2}))
    first = Setup(reply(text="first answer"), conn=conn, run=RUN)
    second = Setup(reply(text="second answer"), conn=conn, run=second_run)

    assert first.gateway.complete(REQUEST, max_output_tokens=700).text == "first answer"
    assert second.gateway.complete(REQUEST, max_output_tokens=700).text == "second answer"

    assert len(first.llm.calls) == len(second.llm.calls) == 1
    stored = [(c.run.repetition, c.step, c.response.text) for c in read_calls(conn, "sweep-1")]
    assert stored == [(1, 1, "first answer"), (2, 1, "second answer")]


@pytest.mark.parametrize(
    "change",
    [{"sweep_id": "sweep-2"}, {"task_id": "12"}, {"variant": "team"}, {"repetition": 2}],
)
def test_a_stored_response_is_reused_only_by_the_same_run(change: dict) -> None:
    first = Setup(reply(text="first answer"))
    first.gateway.complete(REQUEST, max_output_tokens=700)
    other = Setup(
        reply(text="new answer"), conn=first.conn, run=RunKey(**(RUN.model_dump() | change))
    )

    assert other.gateway.complete(REQUEST, max_output_tokens=700).text == "new answer"
    assert len(other.llm.calls) == 1


def test_identical_calls_within_one_run_are_two_steps_and_two_provider_calls() -> None:
    setup = Setup(reply(text="first answer"), reply(text="second answer"))

    texts = [setup.gateway.complete(REQUEST, max_output_tokens=700).text for _ in range(2)]

    assert texts == ["first answer", "second answer"]
    assert len(setup.llm.calls) == 2
    assert [c.step for c in read_calls(setup.conn, RUN.sweep_id)] == [1, 2]


class Crash(BaseException):
    """The process dies: nothing in the gateway catches this."""


def crash(_seconds: float) -> None:
    raise Crash


def answer(gateway: Gateway, question: LLMRequest) -> tuple[str, str | None]:
    """What a run keeps of one call: the text and the call id its event will carry."""
    return gateway.complete(question, max_output_tokens=700).text, gateway.last_call_id


def test_a_restarted_run_reuses_completed_calls_and_repeats_none(tmp_path) -> None:
    path = tmp_path / "devteam.db"
    questions = [ask("plan it"), ask("write it"), ask("test it")]
    # The first process: steps 1 and 2 are answered, step 3 fails once, and the process
    # dies during the pause before the next attempt.
    conn = db.connect(path)
    db.migrate(conn)
    first_llm = ScriptedLLM(
        Session(steps=[reply(text="one"), reply(text="two"), failure("transient")])
    )
    first = Gateway(first_llm, CallLog(conn, RUN, PARAMETERS), sleep=crash)
    answers = [answer(first, question) for question in questions[:2]]
    with pytest.raises(Crash):
        first.complete(questions[2], max_output_tokens=700)
    conn.close()

    # The restarted process asks the same questions from the first one. Its scripted LLM
    # knows only the answer of step 3: a provider call for step 1 or 2 would fail the test.
    restarted = Setup(reply(text="three"), conn=migrated(path))
    again = [answer(restarted.gateway, question) for question in questions]

    assert again[:2] == answers
    assert [text for text, _ in again] == ["one", "two", "three"]
    assert [call.request for call in restarted.llm.calls] == [questions[2]]
    stored = [(c.step, c.attempt, c.outcome) for c in read_calls(restarted.conn, RUN.sweep_id)]
    assert stored == [
        (1, 1, "response"),
        (2, 1, "response"),
        (3, 1, "transient_error"),
        (3, 2, "response"),  # the attempt numbers of step 3 go on
    ]


def test_a_resumed_run_that_asks_something_else_is_stopped() -> None:
    first = Setup(reply())
    first.gateway.complete(REQUEST, max_output_tokens=700)
    resumed = Setup(reply(), conn=first.conn)
    changed = REQUEST.model_copy(update={"prompt_version": "v2"})

    with pytest.raises(ResumeMismatchError, match="another prompt_version"):
        resumed.gateway.complete(changed, max_output_tokens=700)

    assert resumed.llm.calls == []
    assert resumed.gateway.last_call_id is None
