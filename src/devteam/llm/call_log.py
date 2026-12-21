"""Record of every attempt of every LLM request and response.

Stores the model configuration, the effort level, the prompt version, the token usage and
the parts of the request, each tagged by origin: our template, a public task field, model
output or sandbox output. The leak audit relies on these tags. Rows are persisted through
`devteam.storage` (table `llm_calls`, migrations 2 and 3).

How the gateway uses the log:

- A gateway serves one run, and its call log is bound to the run's key: sweep, task,
  variant, repetition and, from the second start on, the start number (`RunKey`). The
  request itself carries none of them.
- The gateway numbers the calls of a run that got a response: step 1, 2, 3, ... The
  attempts of one step are numbered 1, 2, 3, ... A failed attempt uses up no step.
- Every attempt is one row: a response, a transient error or a fatal error. The row is
  written when the client has returned or raised. Any other exception of the client is
  written as a fatal error too: it may come from a bug after a call that was paid for.
- A failed attempt has no usage, except when the provider billed a response that the
  adapter could not use (`BilledResponseError` of the gateway). The budget ledger counts
  such an attempt, and `billed_usage` returns it with the responses of its step, so the
  ledger of a resumed run includes it.
- Reuse: if a step already has a response in the log, the gateway returns it and calls
  nobody. A stored response is reused only for the same sweep, task, variant, repetition,
  start number and step number, so two repetitions with identical prompts still make two
  provider calls. A failed attempt is never reused: the step is tried again, and its
  attempt numbers go on.
- The start number (migration 3) is how a voided run is started again fresh
  (docs/protocol.md, section 10). The first start of a manifest entry (task, variant,
  repetition) stores no start number, so it stores what it stored before the number
  existed. The start that replaces a voided run is start 2: it is another key, so it
  reuses no answer of the first start and its ledger begins at zero. The sweep id is the
  same in both, so `read_calls` returns every start of a sweep.
- The attempt numbers of a step go on from one start to the next, like after a restart:
  if the first start used attempts 1 and 2 of step 1, the first attempt of step 1 in
  start 2 is attempt 3. The table's uniqueness rule for the place of an attempt is older
  than the start number and cannot be changed (see the migration script).

Resuming a run: the engine builds a new gateway with the same run key and makes the run's
calls again from the first one. Every step that has a response gets it back from the log,
and the first step without one goes to the provider. This works because every call is a
fresh prompt built from stored artifacts (docs/protocol.md, section 3), so a resumed run
asks the same questions in the same order. That holds only if the resumed run builds its
prompts from what is stored, execution reports included, and does not run the sandbox
again for an execution that is already stored. The log checks it: if a reused step was
asked something else, or the log's parameters differ from the stored ones, it raises
`ResumeMismatchError` instead of returning the answer to another question.

`parameters` is what the adapter makes every call with (its `call_parameters`: provider,
model, effort level, thinking, retries, SDK version). The log stores it as JSON without
knowing its keys. The model id that the provider returned is stored with each response.

The id of a call is the SHA-256 of its row (`call_id_of`), like the hash of an artifact.
An event that carries the id therefore puts the whole call under the hash chain, and
`verify_calls` finds a row that was changed outside the application. The start number
goes into the id only when it is set, so the id of a first start, and of every row
written before the column existed, is the hash of the row as it always was.

The leak audit reads a sweep with `read_calls` (docs/protocol.md, section 9).

Requirements (docs/requirements.md): N3, N6.
"""

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field

from devteam.domain.models import FrozenModel
from devteam.llm.client import LLMRequest, LLMResponse, TokenUsage
from devteam.storage.db import utc_now, write_transaction
from devteam.storage.event_log import canonical_json

Outcome = Literal["response", "transient_error", "fatal_error"]

# Every column of `llm_calls` except `seq`, `call_id` and the columns that later migrations
# added. All of them go into the call id.
HASHED_COLUMNS = (
    "sweep_id",
    "task_id",
    "variant",
    "repetition",
    "step",
    "attempt",
    "role",
    "call_kind",
    "prompt_version",
    "parts",
    "output_schema",
    "max_output_tokens",
    "parameters",
    "outcome",
    "response_text",
    "model_id",
    "stop",
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "error",
    "created_at",
)

# Columns added after the first rows were written. Each goes into the call id only when
# it is set: a row without it keeps the id it was given, like an event of the event log.
LATER_COLUMNS = ("start",)

_USAGE = ("input_tokens", "output_tokens", "cached_input_tokens")
_ENTRY = "sweep_id = ? AND task_id = ? AND variant = ? AND repetition = ?"
# One step of one run. `IS` also matches a first start, which has no start number (NULL).
_SAME_STEP = f"{_ENTRY} AND start IS ? AND step = ?"
# One step of one manifest entry, in every start of it.
_STEP_OF_ENTRY = f"{_ENTRY} AND step = ?"


class ResumeMismatchError(RuntimeError):
    """A resumed run asked something else at a step than the stored call was asked."""


class RunKey(FrozenModel):
    """One run of a sweep: the part of a call's place that the request does not carry.

    `start` is the start number: which fresh start of one manifest entry (task, variant,
    repetition) the run belongs to. It is None for the first start and 2 for the start
    that replaces a voided run. A run outside a sweep has one start only, so it is None
    there too. Starting an interrupted run again keeps the key, start number included.
    """

    sweep_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    variant: str = Field(min_length=1)
    repetition: int = Field(ge=1)
    start: int | None = Field(default=None, ge=2)


@dataclass(frozen=True)
class LoggedCall:
    """One attempt as stored in the call log."""

    call_id: str
    run: RunKey
    step: int
    attempt: int
    request: LLMRequest  # its parts keep their origin tags
    max_output_tokens: int  # the limit the client was given
    parameters: dict[str, Any]
    outcome: Outcome
    response: LLMResponse | None  # None for a failed attempt
    usage: TokenUsage | None  # billed tokens: of the response, or of a billed failed attempt
    error: str | None  # error type and message of a failed attempt
    created_at: str  # UTC, ISO 8601


def call_id_of(columns: Mapping[str, Any]) -> str:
    """Return the id of a call: SHA-256 of its stored columns, in the event log's JSON form.

    A column of `LATER_COLUMNS` is left out when it is empty.
    """
    hashed = {name: columns[name] for name in HASHED_COLUMNS}
    hashed |= {name: columns[name] for name in LATER_COLUMNS if columns[name] is not None}
    return hashlib.sha256(canonical_json(hashed).encode("ascii")).hexdigest()


class CallLog:
    """The call log of one run."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        run: RunKey,
        parameters: Mapping[str, Any],
        clock: Callable[[], str] = utc_now,
    ) -> None:
        """Log the calls of `run`, made with `parameters`. `conn` must be migrated.

        `parameters` is the adapter's `call_parameters`; it must be convertible to JSON.
        `clock` exists for tests.
        """
        if not isinstance(parameters, Mapping):
            raise TypeError("parameters must be a mapping, such as the adapter's call_parameters")
        self._conn = conn
        self._run = run
        self._parameters = canonical_json(dict(parameters))  # fails here if it is not JSON
        self._clock = clock

    @property
    def run(self) -> RunKey:
        """The run whose calls this log records."""
        return self._run

    def response_for(self, step: int, request: LLMRequest) -> LoggedCall | None:
        """Return the stored response of `step`, or None if the step has none yet.

        Raises `ResumeMismatchError` if the stored call had another request or other
        parameters. The response limit is not compared: the budget sets it after this.
        """
        query = f"SELECT * FROM llm_calls WHERE {_SAME_STEP} AND outcome = 'response'"
        row = _query(self._conn, query, (*self._key(), step)).fetchone()
        if row is None:
            return None
        asked = _request_columns(request) | {"parameters": self._parameters}
        changed = [name for name, value in asked.items() if row[name] != value]
        if changed:
            raise ResumeMismatchError(
                f"step {step} of run {self._key()} was answered for another "
                f"{', '.join(changed)}: the resumed run does not ask what the run asked before"
            )
        return _to_call(row)

    def record_response(
        self, step: int, request: LLMRequest, max_output_tokens: int, response: LLMResponse
    ) -> str:
        """Store an attempt that got `response` and return its call id."""
        return self._record(step, request, max_output_tokens, "response", response=response)

    def record_failure(
        self,
        step: int,
        request: LLMRequest,
        max_output_tokens: int,
        error: Exception,
        *,
        transient: bool,
        usage: TokenUsage | None = None,
    ) -> str:
        """Store an attempt that failed with `error` and return its call id.

        `usage` is set only if the provider billed the attempt anyway.
        """
        # Provider text can contain half a character; store it as an escape sequence.
        message = f"{type(error).__name__}: {error}".encode("utf-8", "backslashreplace")
        outcome = "transient_error" if transient else "fatal_error"
        return self._record(
            step, request, max_output_tokens, outcome, error=message.decode(), usage=usage
        )

    def billed_usage(self, step: int) -> list[tuple[str, str, TokenUsage]]:
        """Return role, kind of call and usage of every billed attempt of `step`, in order.

        A response is billed; a failed attempt only if its usage was stored. The gateway
        rebuilds the ledger of a resumed run from this.
        """
        query = (
            f"SELECT role, call_kind, {', '.join(_USAGE)} FROM llm_calls "
            f"WHERE {_SAME_STEP} AND input_tokens IS NOT NULL ORDER BY attempt"
        )
        rows = _query(self._conn, query, (*self._key(), step))
        return [
            (row["role"], row["call_kind"], TokenUsage(**{name: row[name] for name in _USAGE}))
            for row in rows
        ]

    def _record(
        self,
        step: int,
        request: LLMRequest,
        max_output_tokens: int,
        outcome: Outcome,
        *,
        response: LLMResponse | None = None,
        error: str | None = None,
        usage: TokenUsage | None = None,
    ) -> str:
        """Insert one attempt under the write lock: the next attempt number of its step.

        The attempt numbers of a step go on across the starts of its manifest entry, and a
        step has at most one response in each start.
        """
        for name, value in (("step", step), ("max_output_tokens", max_output_tokens)):
            if type(value) is not int:  # SQLite would store another value than the one hashed
                raise TypeError(f"{name} must be an int, got {value!r}")
        columns: dict[str, Any] = {
            **self._run.model_dump(),
            "step": step,
            **_request_columns(request),
            "max_output_tokens": max_output_tokens,
            "parameters": self._parameters,
            "outcome": outcome,
            **_response_columns(response),
            "error": error,
        }
        if usage is not None:  # a failed attempt that was billed
            columns |= usage.model_dump()
        query = (
            "SELECT max(attempt) AS last, "
            "max(outcome = 'response' AND start IS ?) AS answered "
            f"FROM llm_calls WHERE {_STEP_OF_ENTRY}"
        )
        *entry, start = self._key()
        with write_transaction(self._conn):
            row = _query(self._conn, query, (start, *entry, step)).fetchone()
            if row["answered"]:
                raise RuntimeError(
                    f"step {step} of run {self._key()} already has a response; "
                    "is a second process running the same run?"
                )
            columns["attempt"] = (row["last"] or 0) + 1
            columns["created_at"] = self._clock()
            columns["call_id"] = call_id_of(columns)
            names = ", ".join(columns)
            placeholders = ", ".join(f":{name}" for name in columns)
            self._conn.execute(f"INSERT INTO llm_calls ({names}) VALUES ({placeholders})", columns)
        return columns["call_id"]

    def _key(self) -> tuple[str, str, str, int, int | None]:
        """The run key as values for a query: the manifest entry, then the start number."""
        run = self._run
        return (run.sweep_id, run.task_id, run.variant, run.repetition, run.start)


def read_calls(conn: sqlite3.Connection, sweep_id: str) -> list[LoggedCall]:
    """Return every attempt of a sweep, failed ones included, in the order they were written.

    This is what the leak audit reads (docs/protocol.md, section 9): the request parts of
    each attempt with their origin tags, and the text of each response. Every start of a
    manifest entry is included, so the calls of a voided run are read too; `run.start` of
    each call tells them apart. It is None for a first start: compare it as `start or 1`,
    and in SQL as `coalesce(start, 1)`.
    """
    query = "SELECT * FROM llm_calls WHERE sweep_id = ? ORDER BY seq"
    return [_to_call(row) for row in _query(conn, query, (sweep_id,))]


def verify_calls(conn: sqlite3.Connection) -> list[str]:
    """Return the ids of all calls whose row no longer matches its id (empty = fine)."""
    rows = _query(conn, "SELECT * FROM llm_calls ORDER BY seq", ())
    return [row["call_id"] for row in rows if call_id_of(row) != row["call_id"]]


def _query(conn: sqlite3.Connection, query: str, values: tuple[Any, ...]) -> sqlite3.Cursor:
    """Run `query` with rows readable by column name, whatever the connection's settings."""
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(query, values)


def _request_columns(request: LLMRequest) -> dict[str, Any]:
    """Return the columns that store `request`, the JSON ones as canonical text."""
    as_json = request.model_dump(mode="json")
    schema = as_json["output_schema"]
    return {
        "role": request.role,
        "call_kind": request.call_kind,
        "prompt_version": request.prompt_version,
        "parts": canonical_json(as_json["parts"]),
        "output_schema": None if schema is None else canonical_json(schema),
    }


def _response_columns(response: LLMResponse | None) -> dict[str, Any]:
    """Return the columns that store `response`; all of them empty for a failed attempt."""
    if response is None:
        return dict.fromkeys(("response_text", "model_id", "stop", *_USAGE))
    return {
        "response_text": canonical_json(response.text),
        "model_id": response.model_id,
        "stop": response.stop,
        **response.usage.model_dump(),  # the usage columns have the names of its fields
    }


def _to_call(row: sqlite3.Row) -> LoggedCall:
    """Build a `LoggedCall` from a stored row."""
    request = LLMRequest(
        role=row["role"],
        call_kind=row["call_kind"],
        prompt_version=row["prompt_version"],
        parts=json.loads(row["parts"]),
        output_schema=None if row["output_schema"] is None else json.loads(row["output_schema"]),
    )
    usage = None
    if row["input_tokens"] is not None:
        usage = TokenUsage(**{name: row[name] for name in _USAGE})
    response = None
    if row["outcome"] == "response":
        response = LLMResponse(
            text=json.loads(row["response_text"]),
            usage=usage,
            model_id=row["model_id"],
            stop=row["stop"],
        )
    return LoggedCall(
        call_id=row["call_id"],
        run=RunKey(**{name: row[name] for name in RunKey.model_fields}),
        step=row["step"],
        attempt=row["attempt"],
        request=request,
        max_output_tokens=row["max_output_tokens"],
        parameters=json.loads(row["parameters"]),
        outcome=row["outcome"],
        response=response,
        usage=usage,
        error=row["error"],
        created_at=row["created_at"],
    )
