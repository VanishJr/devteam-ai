"""Claude adapter built on the official `anthropic` SDK.

Used for the official evaluation runs. `AnthropicAdapter` implements `LLMClient` for one
model at one effort level. Agents never call it: the gateway does.

One call:

1. The texts of the request parts are joined in their order, with nothing added between
   them, and sent as one user message. The templates own every character of the prompt.
2. If the request has an output schema, the response is requested against it
   (`output_config.format`). The SDK's `transform_schema` first rewrites what the API
   does not accept, for example a minimum length, into the description of the field.
   Checking the response against the handoff type stays the job of `devteam.agents`.
   One thing is lost on the way: a field that is a free dictionary (`dict[str, int]`)
   is requested as an empty object, so a handoff type must not have one.
3. The response comes back with its text, its token usage, the model id the provider
   returned and why the model stopped.

Token usage follows `TokenUsage`: the provider reports tokens read from or written to its
cache separately, so they are added to `input_tokens`. Thinking tokens are already part of
the provider's output tokens.

Why the model stopped, as the provider names it, becomes `stop`:

    end_turn, stop_sequence                     -> "end"
    max_tokens, model_context_window_exceeded   -> "max_tokens" (the response is cut off)
    refusal                                     -> "refusal"

A refusal and a cut-off response are responses, not errors. Any other reason (a tool
call, a paused turn) cannot follow a request without tools. The response was billed all
the same, so it becomes a `BilledResponseError`: a `ProviderError` that carries the usage,
which the gateway adds to the run's ledger.

Errors of the SDK become the two types of `devteam.llm.gateway`. A rate limit, a server
error, a failed connection and a timeout are a `TransientProviderError`, which the gateway
tries again. Everything else is a `ProviderError`: a bad request, a bad key, an answer
that is not a message, and a spend limit, which no pause of a few seconds lifts.

Benchmark mode (docs/protocol.md, section 4): one model, one effort level, no prompt
caching, no fallback model. The SDK's own retries are off, because the gateway retries
and logs every attempt.

Two things here are not part of `LLMClient`:

- `count_input_tokens` asks the provider how many input tokens a request has. The budget
  check of the gateway needs the number before the call.
- `call_parameters` is what every call is made with. The call log (B-15) stores it.

Requirements (docs/requirements.md): N5, N6.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Self

import anthropic

from devteam.config import Settings, SettingsError
from devteam.llm.client import LLMRequest, LLMResponse, TokenUsage
from devteam.llm.gateway import BilledResponseError, ProviderError, TransientProviderError

if TYPE_CHECKING:
    import httpx2  # the HTTP library of the SDK; needed here only to name a type

# Set here, so that `ANTHROPIC_BASE_URL` in the environment cannot send the calls elsewhere.
API_BASE_URL = "https://api.anthropic.com"
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# The SDK's own limits: 10 minutes for a response, 5 seconds to connect. They are passed
# with every model call because the SDK otherwise refuses a call without streaming whose
# response limit is above about 21,000 tokens.
REQUEST_TIMEOUT_S = 600.0
CONNECT_TIMEOUT_S = 5.0

STOP_BY_REASON = {
    "end_turn": "end",
    "stop_sequence": "end",
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens",
    "refusal": "refusal",
}

# Rate limits that no retry within seconds can pass.
SPEND_LIMIT_ERRORS = (
    anthropic.EnforcedSpendLimitReachedError,
    anthropic.ContractSpendLimitReachedError,
)
TRANSIENT_ERRORS = (
    anthropic.RateLimitError,  # 429
    anthropic.InternalServerError,  # 500 and above, an overloaded API included
    anthropic.RequestTimeoutError,  # 408
    anthropic.APIConnectionError,  # no response at all: failed connection or timeout
)


@contextmanager
def _provider_errors() -> Iterator[None]:
    """Turn an error of the SDK into `TransientProviderError` or `ProviderError`."""
    try:
        yield
    except SPEND_LIMIT_ERRORS as error:
        raise ProviderError(_describe(error)) from error
    except TRANSIENT_ERRORS as error:
        raise TransientProviderError(_describe(error)) from error
    except (anthropic.AnthropicError, ValueError) as error:
        # ValueError: the SDK could not write the request or read the answer as JSON.
        raise ProviderError(_describe(error)) from error


def _describe(error: Exception) -> str:
    """Name the error for the log. The SDK's message has the status and the request id."""
    text = f"Claude API call failed with {type(error).__name__}: {error}"
    if isinstance(error, anthropic.APIStatusError) and "retry-after" in error.response.headers:
        text += f" (retry-after: {error.response.headers['retry-after']} s)"
    return text


class AnthropicAdapter:
    """Implements `LLMClient` with one Claude model at one effort level."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        effort: str,
        transport: "httpx2.BaseTransport | None" = None,
    ) -> None:
        """Build the SDK client. No call is made yet.

        The key is always passed in, so the SDK never looks for one in the environment.
        Only tests pass a `transport`: a mock one, so that no test opens a connection.
        """
        if not api_key:
            raise SettingsError("the Claude adapter needs a key: ANTHROPIC_API_KEY is empty")
        if not model:
            raise SettingsError("the Claude adapter needs a model: DEVTEAM_MODEL is empty")
        if effort not in EFFORT_LEVELS:
            raise SettingsError(
                f"DEVTEAM_EFFORT must be one of {', '.join(EFFORT_LEVELS)}, got {effort!r}"
            )
        self._model = model
        self._effort = effort
        self._client = anthropic.Anthropic(
            api_key=api_key,
            base_url=API_BASE_URL,
            max_retries=0,  # the gateway retries (docs/protocol.md, section 4)
            http_client=anthropic.DefaultHttpxClient(transport=transport),
        )

    @classmethod
    def from_settings(
        cls, settings: Settings, *, transport: "httpx2.BaseTransport | None" = None
    ) -> Self:
        """Build the adapter from the settings. Fails if the Claude key is not set."""
        if settings.provider != "anthropic":
            raise SettingsError(
                f"the Claude adapter needs DEVTEAM_PROVIDER=anthropic, got {settings.provider!r}"
            )
        return cls(
            api_key=settings.api_key(),
            model=settings.model,
            effort=settings.effort,
            transport=transport,
        )

    @property
    def call_parameters(self) -> dict[str, str | int | float | bool]:
        """What every call of this adapter is made with, ready to be stored as JSON."""
        return {
            "provider": "anthropic",
            "model": self._model,
            "effort": self._effort,
            "thinking": "adaptive",
            "prompt_caching": False,
            "sdk_max_retries": 0,
            "timeout_s": REQUEST_TIMEOUT_S,
            "sdk_version": anthropic.__version__,
        }

    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse:
        """Make one model call that may produce at most `max_output_tokens` tokens.

        Thinking tokens count towards the limit. Raises `TransientProviderError` or
        `ProviderError` as the module docstring describes.
        """
        fields = self._request_fields(request)
        timeout = anthropic.Timeout(REQUEST_TIMEOUT_S, connect=CONNECT_TIMEOUT_S)
        with _provider_errors():
            message = self._client.messages.create(
                max_tokens=max_output_tokens, timeout=timeout, **fields
            )
        # A proxy or a login page can answer with status 200 and no message.
        if not isinstance(message, anthropic.types.Message) or message.usage is None:
            raise ProviderError("the Claude API answered with something that is not a message")
        usage = message.usage
        cache_read = usage.cache_read_input_tokens or 0
        cache_written = usage.cache_creation_input_tokens or 0
        tokens = TokenUsage(
            input_tokens=usage.input_tokens + cache_read + cache_written,
            output_tokens=usage.output_tokens,
            cached_input_tokens=cache_read,
        )
        stop = STOP_BY_REASON.get(message.stop_reason)
        if stop is None:
            raise BilledResponseError(
                f"Claude stopped for a reason the adapter does not expect: "
                f"{message.stop_reason!r}. The response of {message.model} used "
                f"{tokens.input_tokens} input and {tokens.output_tokens} output tokens.",
                usage=tokens,
            )
        return LLMResponse(
            # Thinking blocks are skipped: their text is empty unless it is asked for.
            text="".join(block.text for block in message.content if block.type == "text"),
            usage=tokens,
            model_id=message.model,
            stop=stop,
        )

    def count_input_tokens(self, request: LLMRequest) -> int:
        """Ask the provider how many input tokens `complete` would use for `request`.

        The call is free of charge and produces no response, but it is a call to the
        provider: it can fail with the same errors as `complete`. The provider calls the
        number an estimate, so the ledger still counts the usage of the real response.
        """
        fields = self._request_fields(request)
        with _provider_errors():
            count = self._client.messages.count_tokens(**fields)
        if not isinstance(count, anthropic.types.MessageTokensCount):
            raise ProviderError("the Claude API answered with something that is not a count")
        return count.input_tokens

    def _request_fields(self, request: LLMRequest) -> dict[str, Any]:
        """Build what `complete` and `count_input_tokens` send alike, so they cannot differ."""
        prompt = "".join(part.text for part in request.parts)
        if not prompt.strip():
            raise ProviderError("the request has no text to send: every part is empty")
        output_config: dict[str, Any] = {"effort": self._effort}
        if request.output_schema is not None:
            try:
                schema = anthropic.transform_schema(request.output_schema)
            except Exception as error:  # the SDK has no error type of its own for a bad schema
                raise ProviderError(
                    f"the output schema cannot be sent to Claude: {error}"
                ) from error
            output_config["format"] = {"type": "json_schema", "schema": schema}
        return {
            "model": self._model,
            "messages": [{"role": "user", "content": prompt}],
            "thinking": {"type": "adaptive"},
            "output_config": output_config,
        }
