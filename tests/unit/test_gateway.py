"""The gateway passes every call to its client, keeps the run's budget and retries only
transient errors."""

import copy
import inspect
import pickle
from typing import get_type_hints

import pytest
from pydantic import ValidationError

from devteam.llm.budget import BudgetExhaustedError, Ledger
from devteam.llm.call_log import CallLog, ResumeMismatchError, RunKey, read_calls
from devteam.llm.client import LLMClient, LLMRequest, RequestPart, TokenUsage
from devteam.llm.fake import ScriptedLLM, ScriptedSessionError, Session, SessionStep
from devteam.llm.gateway import (
    BilledResponseError,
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
        options = {"token_cap": 30_000, "sleep": self.pauses.append} | gateway_options
        self.gateway = Gateway(self.llm, self.log, **options)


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
    [
        {"sweep_id": "sweep-2"},
        {"task_id": "12"},
        {"variant": "team"},
        {"repetition": 2},
        {"start": 2},  # RUN is a first start
    ],
)
def test_a_stored_response_is_reused_only_by_the_same_run(change: dict) -> None:
    first = Setup(reply(text="first answer"))
    first.gateway.complete(REQUEST, max_output_tokens=700)
    other = Setup(
        reply(text="new answer"), conn=first.conn, run=RunKey(**(RUN.model_dump() | change))
    )

    assert other.gateway.complete(REQUEST, max_output_tokens=700).text == "new answer"
    assert len(other.llm.calls) == 1


def test_a_new_start_of_a_run_calls_the_provider_again_and_its_ledger_begins_at_zero() -> None:
    voided = Setup(reply(usage=TokenUsage(input_tokens=300, output_tokens=40)))  # first start
    voided.gateway.complete(REQUEST, max_output_tokens=700)
    again = Setup(
        reply(text="new answer", usage=TokenUsage(input_tokens=50, output_tokens=12)),
        conn=voided.conn,
        run=RunKey(**(RUN.model_dump() | {"start": 2})),
    )

    assert again.gateway.complete(REQUEST, max_output_tokens=700).text == "new answer"

    assert len(again.llm.calls) == 1
    assert (voided.gateway.ledger.total, again.gateway.ledger.total) == (340, 62)
    # A gateway built again on each key rebuilds only that start's ledger from the log.
    for start, total in ((None, 340), (2, 62)):
        key = RunKey(**(RUN.model_dump() | {"start": start}))
        resumed = Setup(conn=voided.conn, run=key)
        resumed.gateway.complete(REQUEST, max_output_tokens=700)
        assert (resumed.llm.calls, resumed.gateway.ledger.total) == ([], total)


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
    first = Gateway(first_llm, CallLog(conn, RUN, PARAMETERS), token_cap=30_000, sleep=crash)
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


# --- budget and ledger (B-14) --------------------------------------------------------------


def count(request: LLMRequest) -> int:
    """What the scripted LLM counts for `request` before a call."""
    return ScriptedLLM(Session(steps=[])).count_input_tokens(request)


def usage(input_tokens: int, output_tokens: int) -> TokenUsage:
    return TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens)


def asked(role: str, call_kind: str, text: str = "Do your part.") -> LLMRequest:
    return LLMRequest(
        role=role,
        call_kind=call_kind,
        prompt_version="v1",
        parts=[RequestPart(origin="template", text=text)],
        output_schema=None,
    )


def limits(llm: ScriptedLLM) -> list[int]:
    """The response limit of every call the client got."""
    return [call.max_output_tokens for call in llm.calls]


COUNTED = count(REQUEST)


def test_under_the_cap_each_call_may_use_what_is_left_of_the_budget() -> None:
    setup = Setup(reply(usage=usage(1_000, 400)), reply(usage=usage(1_500, 300)), token_cap=10_000)

    for _ in range(2):
        setup.gateway.complete(REQUEST, max_output_tokens=10_000)

    assert setup.llm.counted == [REQUEST, REQUEST]  # counted before each call
    assert limits(setup.llm) == [10_000 - COUNTED, 10_000 - 1_400 - COUNTED]
    assert setup.gateway.ledger.total == 3_200


def test_the_ledger_counts_the_usage_of_the_response_not_the_count_before_it() -> None:
    setup = Setup(reply(usage=usage(50, 12)))

    setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert COUNTED != 50
    assert setup.gateway.ledger.total == 62
    [entry] = setup.gateway.ledger.entries
    assert (entry.role, entry.call_kind, entry.usage) == ("coder", "code", usage(50, 12))


def test_a_call_with_exactly_2000_tokens_left_for_the_response_is_made() -> None:
    cap = 1_400 + COUNTED + 2_000
    setup = Setup(reply(usage=usage(1_000, 400)), reply(usage=usage(COUNTED, 900)), token_cap=cap)

    for _ in range(2):
        setup.gateway.complete(REQUEST, max_output_tokens=cap)

    assert limits(setup.llm)[1] == 2_000


def test_a_call_with_less_than_2000_tokens_left_is_refused_without_a_model_call() -> None:
    cap = 1_400 + COUNTED + 1_999
    setup = Setup(reply(usage=usage(1_000, 400)), reply(), token_cap=cap)
    setup.gateway.complete(REQUEST, max_output_tokens=cap)

    with pytest.raises(BudgetExhaustedError, match="at least 2000 are needed") as raised:
        setup.gateway.complete(REQUEST, max_output_tokens=cap)

    assert not isinstance(raised.value, ProviderError)  # not an outage: the run is a result
    assert len(setup.llm.calls) == 1
    assert len(read_calls(setup.conn, RUN.sweep_id)) == 1  # no attempt, so no row
    assert setup.gateway.ledger.total == 1_400
    assert setup.gateway.last_call_id is None


def test_a_response_cut_off_by_the_budget_is_counted_and_ends_the_run() -> None:
    cap = COUNTED + 3_000
    cut_off = reply(text="def add(a,", stop="max_tokens", usage=usage(COUNTED, 3_000))
    setup = Setup(cut_off, reply(), token_cap=cap)

    with pytest.raises(BudgetExhaustedError, match="cut off, and the run has used"):
        setup.gateway.complete(REQUEST, max_output_tokens=cap)

    assert setup.gateway.ledger.total == cap  # counted
    [call] = read_calls(setup.conn, RUN.sweep_id)  # and kept in the call log
    assert (call.outcome, call.response.stop, call.max_output_tokens) == (
        "response",
        "max_tokens",
        3_000,
    )
    assert setup.gateway.last_call_id is None  # no revision can point at the cut-off text
    # Nothing is left: the next call is refused before the provider is asked.
    with pytest.raises(BudgetExhaustedError):
        setup.gateway.complete(REQUEST, max_output_tokens=cap)
    assert len(setup.llm.calls) == 1


def test_a_response_cut_off_where_the_callers_limit_equals_what_is_left_ends_the_run() -> None:
    cap = COUNTED + 5_000
    cut_off = reply(stop="max_tokens", usage=usage(COUNTED, 5_000))
    setup = Setup(cut_off, token_cap=cap)

    with pytest.raises(BudgetExhaustedError):
        setup.gateway.complete(REQUEST, max_output_tokens=5_000)

    assert limits(setup.llm) == [5_000]  # both limits were 5,000
    assert setup.gateway.last_call_id is None


def test_several_roles_share_one_budget() -> None:
    plan, code, tests = asked("planner", "plan"), asked("coder", "code"), asked("tester", "tests")
    steps = [
        reply(role="planner", call_kind="plan", usage=usage(600, 200)),
        reply(role="coder", call_kind="code", usage=usage(900, 500)),
        reply(role="tester", call_kind="tests", usage=usage(1_100, 400)),
    ]
    setup = Setup(*steps, token_cap=10_000)

    for request in (plan, code, tests):
        setup.gateway.complete(request, max_output_tokens=10_000)

    counted = count(plan)  # the three requests have the same length
    assert limits(setup.llm) == [10_000 - counted, 9_200 - counted, 7_800 - counted]
    assert setup.gateway.ledger.tokens_by_role() == {
        "planner": 800,
        "coder": 1_400,
        "tester": 1_500,
    }
    assert setup.gateway.ledger.total == 3_700


def test_what_one_role_used_is_missing_for_the_next() -> None:
    plan, code, tests = asked("planner", "plan"), asked("coder", "code"), asked("tester", "tests")
    cap = 800 + 1_400 + count(tests) + 1_999
    steps = [
        reply(role="planner", call_kind="plan", usage=usage(600, 200)),
        reply(role="coder", call_kind="code", usage=usage(900, 500)),
    ]
    setup = Setup(*steps, token_cap=cap)
    setup.gateway.complete(plan, max_output_tokens=cap)
    setup.gateway.complete(code, max_output_tokens=cap)

    with pytest.raises(BudgetExhaustedError):
        setup.gateway.complete(tests, max_output_tokens=cap)
    assert len(setup.llm.calls) == 2


class BilledOnce:
    """A client whose response is billed but cannot be used, like an unknown stop reason."""

    def __init__(self, billed: TokenUsage) -> None:
        self.billed = billed
        self.calls = 0

    def count_input_tokens(self, request: LLMRequest) -> int:
        return count(request)

    def complete(self, request: LLMRequest, max_output_tokens: int):
        self.calls += 1
        raise BilledResponseError(
            "stopped for a reason the adapter does not expect", usage=self.billed
        )


def test_a_billed_response_that_cannot_be_used_is_counted_logged_and_raised() -> None:
    conn = migrated(":memory:")
    log = CallLog(conn, RUN, PARAMETERS)
    gateway = Gateway(BilledOnce(usage(50, 12)), log, token_cap=30_000, sleep=lambda _: None)

    with pytest.raises(BilledResponseError) as raised:
        gateway.complete(REQUEST, max_output_tokens=700)

    assert not isinstance(raised.value, TransientProviderError)  # not tried again
    assert gateway.ledger.total == 62
    [call] = read_calls(conn, RUN.sweep_id)
    assert (call.outcome, call.response, call.usage) == ("fatal_error", None, usage(50, 12))
    assert log.billed_usage(1) == [("coder", "code", usage(50, 12))]


def test_a_billed_response_error_keeps_its_usage_when_copied_or_pickled() -> None:
    error = BilledResponseError("unexpected stop reason", usage=usage(50, 12))

    for again in (copy.copy(error), pickle.loads(pickle.dumps(error))):
        assert (str(again), again.usage) == ("unexpected stop reason", usage(50, 12))


def test_a_billed_failure_is_counted_again_after_a_restart(tmp_path) -> None:
    path = tmp_path / "devteam.db"
    first = Gateway(
        BilledOnce(usage(50, 12)), CallLog(migrated(path), RUN, PARAMETERS), token_cap=30_000
    )
    with pytest.raises(BilledResponseError):
        first.complete(REQUEST, max_output_tokens=30_000)

    restarted = Setup(reply(usage=usage(60, 20)), conn=migrated(path))
    restarted.gateway.complete(REQUEST, max_output_tokens=30_000)

    # The budget of the new attempt already knew the billed one.
    assert limits(restarted.llm) == [30_000 - 62 - COUNTED]
    assert (
        restarted.gateway.ledger.entries
        == first.ledger.plus("coder", "code", usage(60, 20)).entries
    )


class FlakyCounter(ScriptedLLM):
    """A scripted LLM whose first counts fail with a transient error."""

    def __init__(self, session: Session, failures: int) -> None:
        super().__init__(session)
        self.failures = failures

    def count_input_tokens(self, request: LLMRequest) -> int:
        if self.failures:
            self.failures -= 1
            raise TransientProviderError("counting is overloaded")
        return super().count_input_tokens(request)


def test_a_transient_error_while_counting_is_tried_again_and_logged() -> None:
    conn = migrated(":memory:")
    llm = FlakyCounter(Session(steps=[reply()]), failures=2)
    pauses: list[float] = []
    gateway = Gateway(llm, CallLog(conn, RUN, PARAMETERS), token_cap=30_000, sleep=pauses.append)

    gateway.complete(REQUEST, max_output_tokens=700)

    assert pauses == [2.0, 4.0]
    calls = read_calls(conn, RUN.sweep_id)
    assert [(c.attempt, c.outcome) for c in calls] == [
        (1, "transient_error"),
        (2, "transient_error"),
        (3, "response"),
    ]
    assert calls[0].error == "TransientProviderError: counting is overloaded"


def test_counting_that_still_fails_after_the_last_attempt_is_a_logged_outage() -> None:
    conn = migrated(":memory:")
    llm = FlakyCounter(Session(steps=[reply()]), failures=3)
    gateway = Gateway(llm, CallLog(conn, RUN, PARAMETERS), token_cap=30_000, sleep=lambda _: None)

    with pytest.raises(ProviderUnavailableError, match=r"still fails after 3 attempt\(s\)"):
        gateway.complete(REQUEST, max_output_tokens=700)

    assert llm.calls == []
    calls = read_calls(conn, RUN.sweep_id)
    assert [c.outcome for c in calls] == ["transient_error"] * 3
    assert {c.max_output_tokens for c in calls} == {700}  # the caller's limit: no other yet


class RejectedCount(ScriptedLLM):
    """A scripted LLM whose provider rejects the count, as it does a bad key."""

    def count_input_tokens(self, request: LLMRequest) -> int:
        raise ProviderError("invalid x-api-key")


def test_a_count_the_provider_rejects_is_logged_as_a_fatal_error_and_raised() -> None:
    conn = migrated(":memory:")
    llm = RejectedCount(Session(steps=[reply()]))
    gateway = Gateway(llm, CallLog(conn, RUN, PARAMETERS), token_cap=30_000, sleep=lambda _: None)

    with pytest.raises(ProviderError, match="invalid x-api-key"):
        gateway.complete(REQUEST, max_output_tokens=700)

    assert llm.calls == []
    [call] = read_calls(conn, RUN.sweep_id)
    assert (call.outcome, call.error) == ("fatal_error", "ProviderError: invalid x-api-key")


ROLES = [("planner", "plan"), ("coder", "code"), ("tester", "tests")]
QUESTIONS = [asked(role, kind, f"Step {n}.") for n, (role, kind) in enumerate(ROLES, 1)]
ANSWERS = [
    reply(role="planner", call_kind="plan", usage=usage(600, 200)),
    reply(role="coder", call_kind="code", usage=usage(900, 500)),
    reply(role="tester", call_kind="tests", usage=usage(1_100, 400)),
]


def ledgers_of(gateway: Gateway, questions: list[LLMRequest]) -> list[Ledger]:
    """The ledger before the first call and after every call."""
    seen = [gateway.ledger]
    for question in questions:
        gateway.complete(question, max_output_tokens=10_000)
        seen.append(gateway.ledger)
    return seen


def test_the_ledger_of_a_resumed_run_is_rebuilt_from_the_call_log_and_equals_the_original(
    tmp_path,
) -> None:
    original = Setup(*ANSWERS, token_cap=10_000)
    expected = ledgers_of(original.gateway, QUESTIONS)

    # The same run, interrupted: steps 1 and 2 are answered, step 3 fails once, and the
    # process dies during the pause.
    path = tmp_path / "devteam.db"
    failing = SessionStep(role="tester", call_kind="tests", error="transient")
    first_llm = ScriptedLLM(Session(steps=[*ANSWERS[:2], failing]))
    first = Gateway(
        first_llm, CallLog(migrated(path), RUN, PARAMETERS), token_cap=10_000, sleep=crash
    )
    ledgers_of(first, QUESTIONS[:2])
    with pytest.raises(Crash):
        first.complete(QUESTIONS[2], max_output_tokens=10_000)

    # The restarted process asks again from the first call and knows only step 3.
    restarted = Setup(ANSWERS[2], conn=migrated(path), token_cap=10_000)
    again = ledgers_of(restarted.gateway, QUESTIONS)

    assert again == expected  # before every step and at the end
    assert limits(restarted.llm) == limits(original.llm)[2:]  # same budget for step 3
    assert restarted.llm.counted == [QUESTIONS[2]]  # a reused step is not counted


def test_a_resumed_run_whose_response_was_cut_off_ends_the_same_way(tmp_path) -> None:
    path = tmp_path / "devteam.db"
    cap = 1_400 + COUNTED + 2_500
    cut_off = reply(stop="max_tokens", usage=usage(COUNTED, 2_500))
    first = Setup(reply(usage=usage(1_000, 400)), cut_off, conn=migrated(path), token_cap=cap)
    first.gateway.complete(REQUEST, max_output_tokens=cap)
    with pytest.raises(BudgetExhaustedError):
        first.gateway.complete(REQUEST, max_output_tokens=cap)

    # The process died before the engine wrote the end of the run.
    restarted = Setup(conn=migrated(path), token_cap=cap)  # an empty session: no model call
    restarted.gateway.complete(REQUEST, max_output_tokens=cap)
    with pytest.raises(BudgetExhaustedError, match="cut off"):
        restarted.gateway.complete(REQUEST, max_output_tokens=cap)

    assert restarted.llm.calls == restarted.llm.counted == []
    assert restarted.gateway.ledger == first.gateway.ledger


def test_the_running_total_when_a_revision_is_saved_is_the_sum_of_the_call_log_so_far() -> None:
    setup = Setup(*ANSWERS, token_cap=10_000)

    for question in QUESTIONS:
        setup.gateway.complete(question, max_output_tokens=10_000)
        logged = read_calls(setup.conn, RUN.sweep_id)
        # What the engine reads right after the call and writes into revision_created.
        assert setup.gateway.ledger.total == sum(
            c.response.usage.input_tokens + c.response.usage.output_tokens for c in logged
        )


def test_the_gateway_has_no_iteration_limit() -> None:
    setup = Setup(*[reply(usage=usage(50, 12))] * 15, token_cap=30_000)

    for _ in range(15):
        setup.gateway.complete(REQUEST, max_output_tokens=700)

    assert len(setup.llm.calls) == 15
    assert "iteration" not in str(inspect.signature(Gateway))


def test_the_gateway_needs_a_cap_and_a_client_that_counts() -> None:
    log = CallLog(migrated(":memory:"), RUN, PARAMETERS)

    class AnswersOnly:
        def complete(self, request: LLMRequest, max_output_tokens: int): ...

    with pytest.raises(TypeError, match="count input tokens"):
        Gateway(AnswersOnly(), log, token_cap=30_000)
    with pytest.raises(TypeError, match="token_cap"):
        Gateway(ScriptedLLM(Session(steps=[])), log)
    with pytest.raises(ValidationError):
        Gateway(ScriptedLLM(Session(steps=[])), log, token_cap=0)
