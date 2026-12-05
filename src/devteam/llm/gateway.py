"""LLM gateway: the single point through which every model call passes.

Agents never call a provider adapter. They call `Gateway.complete`, and the gateway calls
the client it was built with: a provider adapter, or the scripted LLM in tests. Both sit
behind the same gateway, so a test takes the same path as a real run.

One call goes through these steps, in this order:

1. Reuse (arrives with B-15): if the call log already holds the response of this step,
   return it and call nobody.
2. Budget (arrives with B-14): count the input tokens, then limit the response to what is
   left of the run's budget or refuse the call.
3. Attempts (here): call the client. A transient provider error is tried again after a
   pause. With B-15 every attempt is written to the call log.
4. Ledger (arrives with B-14): add the usage of the response to the run's ledger.

Retries are the gateway's job, not the adapter's (docs/protocol.md, section 4). An adapter
switches the retries of its SDK off and turns the SDK's errors into the two types defined
here: `TransientProviderError` for a rate limit or a server error, `ProviderError` for
everything else. When the last attempt still fails with a transient error, the gateway
raises `ProviderUnavailableError`: an outage that outlasts the retries is an infrastructure
failure, and such a run is voided, not scored (docs/protocol.md, section 10). A refusal
and a cut-off response are not errors. They come back as responses with `stop` set, and
the gateway does not repeat them.

Requirements (docs/requirements.md): N5, N6.
"""

import math
import time
from collections.abc import Callable

from devteam.llm.client import LLMClient, LLMRequest, LLMResponse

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


class Gateway:
    """Implements `LLMClient` by passing each call to one client, with retries."""

    def __init__(
        self,
        client: LLMClient,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        first_pause_s: float = DEFAULT_FIRST_PAUSE_S,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Wrap `client`. Tests pass their own `sleep`, so that no test waits."""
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

    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse:
        """Make one model call and return its response.

        Raises `ProviderError` if the provider rejects the call, and
        `ProviderUnavailableError` if the last attempt still fails with a transient error.
        """
        if max_output_tokens < 1:
            raise ValueError(f"max_output_tokens must be at least 1, got {max_output_tokens}")
        attempt = 1
        while True:
            try:
                return self._client.complete(request, max_output_tokens)
            except TransientProviderError as error:
                if attempt >= self._max_attempts:
                    raise ProviderUnavailableError(
                        f"the provider still fails after {attempt} attempt(s): {error}"
                    ) from error
            self._sleep(self._first_pause_s * 2 ** (attempt - 1))
            attempt += 1
