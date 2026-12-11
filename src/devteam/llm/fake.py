"""Scripted LLM for unit tests, journey tests and CI. Costs nothing.

Replays a hand-written or recorded session of responses in order and reports token usage
like a real adapter. It remembers every request it answered, so a test can check what a
role was shown. It never guesses: when a request does not fit the session, it raises
`ScriptedSessionError`.

A session is a JSON file (the fixtures in `tests/journeys/fixtures/`) or a `Session`
object built in a test:

    {
      "format": 1,
      "note": "J1 palindrome, hand-written",
      "model_id": "scripted-llm",
      "steps": [
        {"role": "coder", "call_kind": "code", "prompt_version": "v1",
         "text": "def is_palindrome(s): ...",
         "usage": {"input_tokens": 420, "output_tokens": 95, "cached_input_tokens": 0},
         "stop": "end"},
        {"role": "coder", "call_kind": "code", "error": "transient"}
      ]
    }

- `format` is the version of this file format. `note` is free text for the reader.
- `model_id` is returned with every response, like the model id a provider returns.
- One step answers one call. Step 1 answers the first call, step 2 the second.
- `role` and `call_kind` say which request the step belongs to. `prompt_version` is
  optional: a recorded session has it, and then it must match too.
- A step is either a response (`text`, `usage`, `stop`) or an `error`. `usage` follows the
  rule of `TokenUsage`: `input_tokens` includes the cached tokens. `stop` defaults to
  "end". An error step makes the scripted LLM raise `TransientProviderError`
  ("transient") or `ProviderError` ("fatal"), which is how the gateway's retries are
  tested without a provider.

The gateway counts the input tokens of a request before it calls (`count_input_tokens`).
The scripted LLM counts one token per four characters of the prompt, rounded up. The count
uses no step of the session and is not a call; the counted requests are kept in `counted`.

Requirements (docs/requirements.md): N8.
"""

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, ValidationError, model_validator

from devteam.domain.models import FrozenModel
from devteam.llm.client import LLMRequest, LLMResponse, TokenUsage
from devteam.llm.gateway import ProviderError, TransientProviderError


class ScriptedSessionError(RuntimeError):
    """The session file is not valid, or a request does not fit the session."""


class SessionStep(FrozenModel):
    """One scripted answer: a response, or a provider error."""

    role: str = Field(min_length=1)
    call_kind: str = Field(min_length=1)
    # Checked against the request only if set.
    prompt_version: str | None = Field(default=None, min_length=1)
    text: str | None = None
    usage: TokenUsage | None = None
    stop: str = "end"  # checked by `LLMResponse` when the session is built
    error: Literal["transient", "fatal"] | None = None

    @model_validator(mode="after")
    def check_step(self) -> Self:
        """A step has either an error or a response, and its usage is consistent."""
        if self.error is not None:
            if self.text is not None or self.usage is not None:
                raise ValueError("an error step has no text and no usage")
            return self
        if self.text is None or self.usage is None:
            raise ValueError("a response step needs both text and usage")
        if self.usage.cached_input_tokens > self.usage.input_tokens:
            raise ValueError("cached_input_tokens is a part of input_tokens and cannot exceed it")
        return self

    def response(self, model_id: str) -> LLMResponse:
        """Build the response of a response step."""
        return LLMResponse(text=self.text, usage=self.usage, model_id=model_id, stop=self.stop)


class Session(FrozenModel):
    """The answers of one run, in the order in which the calls are made."""

    format: Literal[1] = 1
    note: str = ""
    model_id: str = Field(default="scripted-llm", min_length=1)
    steps: list[SessionStep]

    @model_validator(mode="after")
    def check_responses(self) -> Self:
        """Build every response once, so that a bad step is found when the session loads."""
        for step in self.steps:
            if step.error is None:
                step.response(self.model_id)
        return self


def load_session(path: Path) -> Session:
    """Read a session from a JSON file. Raises `ScriptedSessionError` if it is not valid."""
    try:
        return Session.model_validate_json(path.read_text(encoding="utf-8"))
    except (ValidationError, UnicodeDecodeError) as error:
        raise ScriptedSessionError(f"{path} is not a valid session: {error}") from error


@dataclass(frozen=True)
class ScriptedCall:
    """The arguments of one `complete` call, kept for assertions."""

    request: LLMRequest
    max_output_tokens: int


class ScriptedLLM:
    """Implements `LLMClient` by replaying the steps of a session in order."""

    def __init__(self, session: Session) -> None:
        """Store the session: the first call gets the first step."""
        self._session = session
        self._answered = 0  # counted here, so that a test may clear `calls` safely
        self.calls: list[ScriptedCall] = []
        self.counted: list[LLMRequest] = []

    @classmethod
    def from_file(cls, path: Path) -> Self:
        """Build a scripted LLM from a session file."""
        return cls(load_session(path))

    @property
    def steps_left(self) -> int:
        """How many steps have not been asked for yet. 0 after a complete replay."""
        return len(self._session.steps) - self._answered

    def count_input_tokens(self, request: LLMRequest) -> int:
        """Count one token per four characters of the prompt, rounded up."""
        self.counted.append(request)
        return math.ceil(sum(len(part.text) for part in request.parts) / 4)

    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse:
        """Record the call and return the next scripted response, or raise its error.

        A call that does not fit the session raises `ScriptedSessionError` and is not
        recorded.
        """
        steps = self._session.steps
        number = self._answered + 1
        asked = f"{request.role}/{request.call_kind}"
        if number > len(steps):
            raise ScriptedSessionError(
                f"the session has {len(steps)} step(s) but call {number} was made, for {asked}"
            )
        step = steps[number - 1]
        if (step.role, step.call_kind) != (request.role, request.call_kind):
            raise ScriptedSessionError(
                f"step {number} is for {step.role}/{step.call_kind} but the request is for {asked}"
            )
        if step.prompt_version not in (None, request.prompt_version):
            raise ScriptedSessionError(
                f"step {number} belongs to prompt version {step.prompt_version!r} "
                f"but the request has {request.prompt_version!r}: record the session again"
            )
        if step.usage is not None and step.usage.output_tokens > max_output_tokens:
            raise ScriptedSessionError(
                f"step {number} has {step.usage.output_tokens} output tokens "
                f"but the call allows only {max_output_tokens}"
            )
        self._answered = number
        self.calls.append(ScriptedCall(request=request, max_output_tokens=max_output_tokens))
        if step.error == "transient":
            raise TransientProviderError(f"scripted transient error in step {number}")
        if step.error == "fatal":
            raise ProviderError(f"scripted fatal error in step {number}")
        return step.response(self._session.model_id)
