"""Provider-neutral client protocol plus request, response and token-usage types.

A request is a list of parts, each tagged by origin (template, task field, model output,
sandbox output). The leak audit depends on these tags: hidden text in a part that our own
code wrote is a leak, hidden text in model output is memorisation.

Provider adapters, the scripted LLM and the gateway all implement `LLMClient`.

Requirements (docs/requirements.md): N5, N6.
"""

from typing import Any, Literal, Protocol

from pydantic import Field

from devteam.domain.models import FrozenModel

PartOrigin = Literal["template", "task_field", "model_output", "sandbox_output"]


class RequestPart(FrozenModel):
    """One piece of a prompt and where its text came from."""

    origin: PartOrigin
    text: str


class LLMRequest(FrozenModel):
    """One model call as the agents describe it, before any provider-specific format."""

    role: Literal["planner", "coder", "tester", "single"]
    # The five templates of protocol section 3, the dispute step and the repair call.
    call_kind: Literal["plan", "code", "tests", "change_request", "revise", "dispute", "repair"]
    prompt_version: str = Field(min_length=1)
    parts: list[RequestPart]
    output_schema: dict[str, Any] | None  # JSON schema of the expected handoff, if any


class TokenUsage(FrozenModel):
    """Tokens of one call.

    `input_tokens` is every input token of the call, those read from a provider cache
    included. `cached_input_tokens` says how many of them came from a cache; it is never
    added on top. An adapter whose provider reports cached tokens separately adds them to
    `input_tokens`. The budget ledger therefore counts `input_tokens + output_tokens`.
    """

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)  # thinking tokens included
    cached_input_tokens: int = Field(default=0, ge=0)


class LLMResponse(FrozenModel):
    """What one model call returned."""

    text: str
    usage: TokenUsage
    model_id: str  # as returned by the provider
    stop: Literal["end", "max_tokens", "refusal"]


class LLMClient(Protocol):
    """Anything that can answer an `LLMRequest`."""

    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse:
        """Make one model call that may produce at most `max_output_tokens` tokens."""
        ...
