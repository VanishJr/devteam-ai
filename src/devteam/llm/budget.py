"""Token budget and ledger for one run.

A run gets one cap on total tokens: input plus output, thinking included. The cap is
identical for every variant. The gateway applies the rules of this module to every call
(docs/protocol.md, section 4):

- Before a call, the client counts the input tokens of the request. The response may use
  what is left: `cap - ledger total - counted input`, or less if the caller asks for less.
- If fewer than `MIN_RESPONSE_TOKENS` (2,000) would be left for the response, the call is
  refused: `BudgetExhaustedError`, and no model call is made. Exactly 2,000 is allowed.
- A response cut off at its limit is counted. If it leaves fewer than 2,000 tokens, it
  ends the run the same way: no further call could be made. That is always the case when
  the budget set the limit. A response cut off at a lower limit that the caller chose,
  with budget to spare, is the caller's business. The rule needs nothing but the ledger,
  so a resumed run decides the same way.
- After a call, the ledger adds the usage the provider reported, not the count made
  before the call: the provider calls the count an estimate, and the usage is what it
  bills. If the estimate was low, a run can end a few tokens above its cap. The next
  check starts from the real total, so the error does not add up.

The ledger is the list of the run's billed calls: role, kind of call and usage of each.
Its total is the running count of tokens the run has used. The engine records that total
whenever it saves a revision, which makes the comparison at equal spend possible. On
resume the gateway rebuilds the ledger from the call log, so a resumed run gets no extra
budget.

The iteration limit is not here; the orchestrator owns it.

Requirements (docs/requirements.md): F12, N5, E2.
"""

from typing import Protocol, Self

from pydantic import Field, StrictInt

from devteam.domain.models import FrozenModel
from devteam.llm.client import LLMRequest, LLMResponse, TokenUsage

# docs/protocol.md, section 4: a call that would leave less than this for the response is
# refused. A rule of the protocol, not a setting.
MIN_RESPONSE_TOKENS = 2000


class InputTokenCounter(Protocol):
    """Anything that can count the input tokens of a request before it is sent."""

    def count_input_tokens(self, request: LLMRequest) -> int:
        """Return how many input tokens a call with `request` would use."""
        ...


class BudgetExhaustedError(Exception):
    """The run's token cap is reached: the run ends as budget_exhausted.

    Raised for a call that is refused before it is made, and after a cut-off response
    that leaves too little for another call. In both cases nothing of the call reaches
    the caller.
    """


class LedgerEntry(FrozenModel):
    """One billed call: who made it, what kind of call it was, and its usage."""

    role: str
    call_kind: str
    usage: TokenUsage


class Ledger(FrozenModel):
    """The tokens a run has used, against its cap. `plus` returns a new ledger."""

    cap: StrictInt = Field(gt=0)
    entries: tuple[LedgerEntry, ...] = ()

    @property
    def total(self) -> int:
        """Every token the run has used: input plus output, thinking included."""
        return sum(entry.usage.input_tokens + entry.usage.output_tokens for entry in self.entries)

    def plus(self, role: str, call_kind: str, usage: TokenUsage) -> Self:
        """Return the ledger with one more billed call."""
        entry = LedgerEntry(role=role, call_kind=call_kind, usage=usage)
        return self.model_copy(update={"entries": (*self.entries, entry)})

    def tokens_by_role(self) -> dict[str, int]:
        """Tokens used per role."""
        return _tokens_by(self.entries, lambda entry: entry.role)

    def tokens_by_call_kind(self) -> dict[str, int]:
        """Tokens used per kind of call."""
        return _tokens_by(self.entries, lambda entry: entry.call_kind)

    def response_limit(self, input_tokens: int, ceiling: int) -> int:
        """Return the response limit of a call whose input has `input_tokens` tokens.

        It is what is left of the budget after the input, or `ceiling` (the caller's own
        limit) if that is lower. Raises `BudgetExhaustedError` if fewer than
        `MIN_RESPONSE_TOKENS` would be left.
        """
        # Checked here, before any call: a limit that is not an int cannot be logged.
        if type(input_tokens) is not int or input_tokens < 0:
            raise ValueError(f"an input token count must be an int of at least 0: {input_tokens!r}")
        left = self.cap - self.total - input_tokens
        if left < MIN_RESPONSE_TOKENS:
            raise BudgetExhaustedError(
                f"the run has used {self.total} of {self.cap} tokens and the call needs "
                f"{input_tokens} input tokens, which leaves {left} for the response; "
                f"at least {MIN_RESPONSE_TOKENS} are needed"
            )
        return min(left, ceiling)

    def ends_the_run(self, response: LLMResponse) -> bool:
        """Tell whether `response`, already added to this ledger, ends the run.

        It does if it was cut off at its limit and fewer than `MIN_RESPONSE_TOKENS` are
        left: then the budget set the limit, or nothing would be left for another call.
        """
        return response.stop == "max_tokens" and self.cap - self.total < MIN_RESPONSE_TOKENS


def _tokens_by(entries: tuple[LedgerEntry, ...], key) -> dict[str, int]:
    """Add up input plus output tokens of `entries` per `key(entry)`."""
    totals: dict[str, int] = {}
    for entry in entries:
        tokens = entry.usage.input_tokens + entry.usage.output_tokens
        totals[key(entry)] = totals.get(key(entry), 0) + tokens
    return totals
