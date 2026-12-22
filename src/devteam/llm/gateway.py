"""LLM gateway: the single point through which every model call passes.

Agents never call a provider adapter. They call `Gateway.complete`, and the gateway calls
the client it was built with: a provider adapter, or the scripted LLM in tests. Both sit
behind the same gateway, so a test takes the same path as a real run.

One call goes through these steps, in this order:

1. Reuse: if the call log already holds the response of this step, return it and call
   nobody.
2. Budget: the client counts the input tokens, and the response is limited to what is
   left of the run's budget, or the call is refused (`devteam.llm.budget` has the rules).
   The count is a provider call too. It is tried again and logged like a model call when
   it fails; it is free, so a count that succeeds leaves no row.
3. Attempts: call the client with that limit. A transient provider error is tried again
   after a pause. Every attempt is written to the call log: the response, or the error.
   The limit on attempts counts the attempts of one `complete` call (for the count and
   for the model call each); after a restart the step gets new attempts, and their
   numbers in the log go on.
4. Ledger: add the usage of the response to the run's ledger. A cut-off response is
   added too, and ends the run if too little is left after it.

A gateway serves one run and writes to that run's call log. A step is a call of the run
that got a response: step 1, 2, 3, ... To resume an interrupted run, the engine builds a
new gateway on the same call log and makes the run's calls again from the first one. The
steps that have a response are answered from the log, and the first step without one goes
to the provider. `devteam.llm.call_log` describes the rules.

The budget of a run:

- The gateway is built with the run's token cap and keeps the run's `Ledger`. The engine
  passes the cap as `max_output_tokens` too, so that the budget sets every limit, and
  adds `token_cap` to the call log's parameters, so that a run resumed with another cap
  is a `ResumeMismatchError`.
- The run is over when `complete` raises `BudgetExhaustedError`: either the call was
  refused before it was made, or the response was cut off with too little left for
  another call. The cut-off text is not returned, so it cannot become a revision; it
  stays in the call log. The engine then ends the run as budget_exhausted, and the last
  complete revision is final.
- The engine reads `ledger.total`, the running total, when it saves a revision.
- On resume the ledger is rebuilt from the call log as the replay goes: when the gateway
  reaches a step for the first time, it adds every attempt of that step that the log says
  was billed. So the resumed run sees the same ledger before every step as the run before
  it, and gets no extra budget.
- A response that was billed but cannot be used (`BilledResponseError`) is added to the
  ledger and to the call log before the error goes on.

Retries are the gateway's job, not the adapter's (docs/protocol.md, section 4). An adapter
switches the retries of its SDK off and turns the SDK's errors into the two types defined
here: `TransientProviderError` for a rate limit or a server error, `ProviderError` for
everything else. When the last attempt still fails with a transient error, the gateway
raises `ProviderUnavailableError`: an outage that outlasts the retries is an infrastructure
failure. Whether such a run is voided or resumed is a rule of the protocol
(docs/protocol.md, section 10), applied by the sweep runner (B-18). A refusal and a
cut-off response are not errors. They come back as responses with `stop` set, and the
gateway does not repeat them, except that a cut-off response that exhausts the budget
ends the run, as described above.

Requirements (docs/requirements.md): F12, N5, N6.
"""

import math
import time
from collections.abc import Callable
from typing import Protocol

from devteam.llm.budget import BudgetExhaustedError, InputTokenCounter, Ledger
from devteam.llm.call_log import CallLog
from devteam.llm.client import LLMClient, LLMRequest, LLMResponse, TokenUsage

# Defaults until the settings carry these values. The pause doubles after every failed
# attempt: 2 s, then 4 s.
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_FIRST_PAUSE_S = 2.0


class ProviderError(Exception):
    """A provider call failed.

    Raised as it is, it means that repeating the call would not help: bad request, bad
    key. The two subclasses are the failures that are not the request's fault.
    """


class TransientProviderError(ProviderError):
    """A provider call failed for a reason that may pass: rate limit or server error."""


class ProviderUnavailableError(ProviderError):
    """The provider failed with a transient error on every attempt the gateway made."""


class BilledResponseError(ProviderError):
    """The provider answered and billed the call, but the adapter cannot use the response.

    For example a stop reason the adapter does not know. Carries the usage, so that the
    gateway can count the tokens before the error goes on. Not transient.
    """

    def __init__(self, message: str, usage: TokenUsage) -> None:
        super().__init__(message)
        self.usage = usage

    def __reduce__(self) -> tuple:
        """Keep the usage when the error is copied or sent to another process."""
        return type(self), (str(self), self.usage)


class CountingClient(LLMClient, InputTokenCounter, Protocol):
    """A client the gateway can keep within a budget: it answers and counts requests."""


class Gateway:
    """Implements `LLMClient` for one run: reuse, budget, retries and the call log."""

    def __init__(
        self,
        client: CountingClient,
        call_log: CallLog,
        *,
        token_cap: int,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        first_pause_s: float = DEFAULT_FIRST_PAUSE_S,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Wrap `client` for a run with `token_cap` tokens; log every attempt to `call_log`.

        Tests pass their own `sleep`, so that no test waits.
        """
        if not callable(getattr(client, "count_input_tokens", None)):
            raise TypeError("the gateway needs a client that can count input tokens")
        # Written as ranges so that infinity and not-a-number are rejected too.
        if not 1 <= max_attempts < math.inf:
            raise ValueError(f"max_attempts must be a finite number of at least 1: {max_attempts}")
        if not 0 <= first_pause_s < math.inf:
            raise ValueError(
                f"first_pause_s must be a finite number of at least 0: {first_pause_s}"
            )
        self._client = client
        self._max_attempts = max_attempts
        self._first_pause_s = first_pause_s
        self._sleep = sleep
        self._log = call_log
        self._ledger = Ledger(cap=token_cap)
        self._steps_answered = 0
        self._steps_loaded = 0  # the last step whose billed attempts came from the log
        self._last_call_id: str | None = None

    @property
    def ledger(self) -> Ledger:
        """The run's ledger: what it has used of its cap, per role and kind of call."""
        return self._ledger

    @property
    def last_call_id(self) -> str | None:
        """The call id of the response the last `complete` returned; None if it raised.

        An event about the response (a revision, a test suite) carries this id.
        """
        return self._last_call_id

    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse:
        """Make one model call and return its response.

        `max_output_tokens` is the most the caller allows; the budget may allow less.
        Raises `BudgetExhaustedError` if the call is refused or its response was cut off
        with too little left for another call, `ProviderError` if the provider rejects it,
        `ProviderUnavailableError` if the last attempt still fails with a transient error,
        and `ResumeMismatchError` if the log answered this step for another request.
        """
        self._last_call_id = None
        # An int, so that the log stores exactly the value it hashes.
        if type(max_output_tokens) is not int:
            raise TypeError(f"max_output_tokens must be an int, got {max_output_tokens!r}")
        if max_output_tokens < 1:
            raise ValueError(f"max_output_tokens must be at least 1, got {max_output_tokens}")
        step = self._steps_answered + 1
        self._load_billed_usage(step)
        # 1. Reuse.
        stored = self._log.response_for(step, request)
        if stored is not None:
            return self._answered(step, stored.call_id, stored.response)
        # 2. Budget. A failed count is logged with the caller's limit: there is no other yet.
        counted = self._attempts(
            step, request, max_output_tokens, lambda: self._client.count_input_tokens(request)
        )
        limit = self._ledger.response_limit(counted, max_output_tokens)
        # 3. Attempts.
        response = self._attempts(
            step, request, limit, lambda: self._client.complete(request, limit)
        )
        call_id = self._log.record_response(step, request, limit, response)
        self._add(request, response.usage)  # 4. Ledger.
        return self._answered(step, call_id, response)

    def _attempts[T](
        self, step: int, request: LLMRequest, limit: int, provider_call: Callable[[], T]
    ) -> T:
        """Make `provider_call` for `step` until it succeeds, and log every failed attempt.

        A transient error is tried again after a pause, up to the limit on attempts. A
        billed response that cannot be used is added to the ledger. `limit` is the
        response limit that a failed attempt's row stores.
        """
        attempt = 1
        while True:
            try:
                return provider_call()
            except TransientProviderError as error:
                self._log.record_failure(step, request, limit, error, transient=True)
                if attempt >= self._max_attempts:
                    raise ProviderUnavailableError(
                        f"the provider still fails after {attempt} attempt(s): {error}"
                    ) from error
            except BilledResponseError as error:
                self._log.record_failure(
                    step, request, limit, error, transient=False, usage=error.usage
                )
                self._add(request, error.usage)  # 4. Ledger: the response was billed.
                raise
            except Exception as error:  # a rejected call, or a bug after a paid call
                self._log.record_failure(step, request, limit, error, transient=False)
                raise
            self._sleep(self._first_pause_s * 2 ** (attempt - 1))
            attempt += 1

    def _answered(self, step: int, call_id: str, response: LLMResponse) -> LLMResponse:
        """Count `step` as answered by the call `call_id` and return its response.

        Raises `BudgetExhaustedError` instead if the response was cut off and too little
        is left for another call.
        """
        self._steps_answered = step
        if self._ledger.ends_the_run(response):
            raise BudgetExhaustedError(
                f"the response of step {step} was cut off, and the run has used "
                f"{self._ledger.total} of its {self._ledger.cap} tokens"
            )
        self._last_call_id = call_id
        return response

    def _add(self, request: LLMRequest, usage: TokenUsage) -> None:
        """Add the usage of one billed attempt of `request` to the ledger."""
        self._ledger = self._ledger.plus(request.role, request.call_kind, usage)

    def _load_billed_usage(self, step: int) -> None:
        """Add what the log says was billed for `step`, when the gateway first gets there.

        Only a resumed run finds something: the attempts of an earlier process. Later
        attempts of this gateway are added as they happen, so nothing is counted twice.
        """
        if step <= self._steps_loaded:
            return
        for role, call_kind, usage in self._log.billed_usage(step):
            self._ledger = self._ledger.plus(role, call_kind, usage)
        self._steps_loaded = step
