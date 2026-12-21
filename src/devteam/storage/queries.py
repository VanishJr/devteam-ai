"""Read model for the dashboard: read-only views built from the event log.

The dashboard never talks to the database directly. It calls `list_runs` and `get_run`
and gets immutable objects back. The types and both signatures are fixed in
docs/implementation-plan.md, section 4.5.

How the two functions find the database. Their signatures take no path and must not
change, so the application hands the database file to `install_database` once at startup:
the same file the engine writes. A test installs a temporary one. Every call opens its own
connection and closes it at the end. The connection refuses to write (`query_only`). A file
that does not exist yet, or that the engine has opened but not migrated yet, holds no runs.

Reading while the engine writes. Each query is its own short read, so the read model never
keeps the engine waiting longer than one query: a read that held a lock for a whole call
could make an engine commit time out and interrupt a paid run. The events are read first.
The engine stores an artifact and logs a call before it writes the event that names them,
so everything an event names can be found. The call log can be a step ahead of the events
read a moment earlier: tokens count up to the moment of the read.

Where each field comes from:

- Which runs exist, their variant and start time: the event log. `list_runs` reads the
  whole log once (`EventLog.read_all`), `get_run` the events of one run. A run starts
  with `task_submitted`; a retry, which starts with `attempt_started`, arrives with B-25.
- The title: the first line of the task text that is not blank, cut to 80 characters.
  `TaskSpec` has no title field. The task is the artifact that `task_submitted` names by
  its hash: a `TaskSpec` (product run) or a `PublicTask` (benchmark run).
- The state: the state that the run's last event leaves it in (`STATE_AFTER_EVENT`).
- Revisions and the last execution report: the artifacts that `revision_created`,
  `load_checked` and `execution_finished` name. The last execution is the last one in the
  log: if a run stopped after saving a revision and before executing it, the report
  belongs to the revision before. The events say which revision each report is about.
- Tokens: the LLM call log. `tokens_used` is the sum of input and output tokens over every
  billed attempt under the run's key in the call log, counted like the gateway's ledger.
  The event log knows only the total at the last revision, which would be 0 for a run that
  ended before its first revision. A run of a sweep that is started again with the same
  key, for example after an interruption, is a new run on the same call log: the two runs
  share one key and show the same sum (`_call_log_key`). So neither `tokens_used` nor
  `provenance["tokens"]` may be added up over runs: two runs of one key would count the
  same calls twice. A total over a sweep is a sum over the call log, not over the runs.
  A voided run that was started again with a new start number has another key: each of
  the two runs shows only its own tokens.
- Provenance: model id and prompt version of the call that wrote the last revision
  (`revision_created.llm_call_id`), and the tokens per role.

Why the last event decides the state. The engine writes no event while a run rests, so the
state after the last event is the state of the run. Replaying every event through the
state machine would need to know which event records which transition, and that is fixed
only for `single-oneshot`; the loop of B-22 decides it for the other variants. Every event
type has an entry in `STATE_AFTER_EVENT`, and a unit test keeps the table complete:

- `run_failed`, `run_budget_exhausted`, `run_exported`: the run is over.
- `run_ready_for_review`, `run_approved`: the run is in `ready_for_review`. A product run
  waits there for a human, a benchmark run is over. An approved run moves to `exported`
  only when its bundle is written (`run_exported`).
- Every other event: a process still had a step to take. If the log ends there, the run
  is interrupted. A run that a process is driving at this moment looks the same until its
  next event is written; the log cannot tell the two apart.

Requirements (docs/requirements.md): F9, F14.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, Field, TypeAdapter

from devteam.domain.events import (
    ExecutionFinished,
    LoadChecked,
    RevisionCreated,
    TaskSubmitted,
    read_event,
)
from devteam.domain.models import ExecutionReport, FrozenModel, PublicTask, TaskSpec
from devteam.storage.artifacts import ArtifactStore
from devteam.storage.db import SCHEMA_VERSION, SchemaVersionError, connect, schema_version
from devteam.storage.event_log import Event, EventLog

INTERRUPTED = "interrupted"
TITLE_CHARS = 80

# The state a run is in when this event is the last one in its log: a name of
# `orchestrator.state_machine.State`, or "interrupted", which is not a state of the machine.
STATE_AFTER_EVENT: dict[str, str] = {
    "task_submitted": INTERRUPTED,
    "attempt_started": INTERRUPTED,
    "plan_created": INTERRUPTED,
    "revision_created": INTERRUPTED,
    "tests_created": INTERRUPTED,
    "execution_finished": INTERRUPTED,
    "load_checked": INTERRUPTED,
    "change_requested": INTERRUPTED,
    "test_disputed": INTERRUPTED,
    "dispute_settled": INTERRUPTED,
    "run_ready_for_review": "ready_for_review",
    "run_failed": "failed",
    "run_budget_exhausted": "budget_exhausted",
    "changes_requested_by_human": INTERRUPTED,
    "run_approved": "ready_for_review",
    "run_exported": "exported",
    "run_resumed": INTERRUPTED,
}

# The key of a run in the LLM call log: sweep id, task id, variant, repetition and start
# number (None for a first start and outside a sweep).
CallLogKey = tuple[str, str, str, int, int | None]

# A stored task is one of these two; both reject unknown fields, so only one fits.
_STORED_TASK = TypeAdapter(TaskSpec | PublicTask)


class RunSummary(FrozenModel):
    """One line of the run list."""

    run_id: str = Field(min_length=1)
    task_title: str
    variant: str
    state: str  # a state name from proposal section 6, or "interrupted"
    tokens_used: int = Field(ge=0)  # of the run's call log key: never add up over runs
    started_at: AwareDatetime  # a datetime with a time zone; the read model uses UTC


class RunDetail(RunSummary):
    """Everything the run page shows."""

    events: list[dict[str, Any]]  # event type, time and payload, in order
    revisions: list[str]  # code of each revision, oldest first
    last_execution: ExecutionReport | None
    provenance: dict[str, Any]  # model id, prompt version, tokens per role


class DatabaseNotInstalledError(RuntimeError):
    """`list_runs` or `get_run` was called before the application installed a database."""


# The database `list_runs` and `get_run` read. Set once at startup with `install_database`.
_database: Path | None = None


def install_database(database: Path | None) -> None:
    """Make `database` the file that `list_runs` and `get_run` read; None removes it.

    The application calls this once at startup with the file it gives the engine. A test
    installs a temporary file.
    """
    global _database
    _database = database


def list_runs() -> list[RunSummary]:
    """Return a summary of every run, oldest first."""
    with _reading() as conn:
        if conn is None:
            return []
        events_by_run: dict[str, list[Event]] = {}
        for event in EventLog(conn).read_all():
            if event.run_id is not None:
                events_by_run.setdefault(event.run_id, []).append(event)
        tokens = _tokens_per_role(conn)
        store = ArtifactStore(conn)
        titles: dict[str, str] = {}  # by task hash: runs of one benchmark task share it
        summaries = []
        for events in events_by_run.values():
            start = _start_of(events[0])
            if start.task_hash not in titles:
                titles[start.task_hash] = _task_title(store, start.task_hash)
            run_tokens = tokens.get(_call_log_key(start), {})
            summaries.append(
                RunSummary(**_summary_fields(start, events, titles[start.task_hash], run_tokens))
            )
        return summaries


def get_run(run_id: str) -> RunDetail:
    """Return the detail of one run. Raises KeyError if there is no such run."""
    with _reading() as conn:
        stored = EventLog(conn).read_run(run_id) if conn is not None and run_id else []
        if not stored:
            raise KeyError(run_id)
        events = [read_event(event) for event in stored]
        start = _start_of(stored[0])
        tokens = _tokens_per_role(conn).get(_call_log_key(start), {})
        store = ArtifactStore(conn)
        revisions = [event for event in events if isinstance(event, RevisionCreated)]
        reports = [event for event in events if isinstance(event, LoadChecked | ExecutionFinished)]
        last_execution = None
        if reports:
            report_text = _artifact_text(store, reports[-1].report_hash)
            last_execution = ExecutionReport.model_validate_json(report_text)
        return RunDetail(
            **_summary_fields(start, stored, _task_title(store, start.task_hash), tokens),
            events=[
                {"type": event.event_type, "time": event.created_at, "payload": event.payload}
                for event in stored
            ],
            revisions=[_artifact_text(store, revision.code_hash) for revision in revisions],
            last_execution=last_execution,
            provenance=_provenance(conn, revisions[-1] if revisions else None, tokens),
        )


@contextmanager
def _reading() -> Iterator[sqlite3.Connection | None]:
    """Open the installed database for reading. Yields None if it holds no runs yet.

    The connection refuses to write and opens no transaction, so it holds no lock between
    two queries. Raises `SchemaVersionError` for a schema this code does not read.
    """
    if _database is None:
        raise DatabaseNotInstalledError(
            "no database is installed: the application passes its database file to "
            "install_database at startup"
        )
    if not Path(_database).exists():  # connect would create the file
        yield None
        return
    with closing(connect(_database)) as conn:
        conn.execute("PRAGMA query_only = ON")
        version = schema_version(conn)
        if version not in (0, SCHEMA_VERSION):
            raise SchemaVersionError(
                f"the database has schema version {version}, but the read model reads "
                f"version {SCHEMA_VERSION}"
            )
        yield conn if version == SCHEMA_VERSION else None  # 0: not migrated yet


def _start_of(first: Event) -> TaskSubmitted:
    """Return the event that started a run: its first event, which must be task_submitted."""
    event = read_event(first)
    if not isinstance(event, TaskSubmitted):
        raise ValueError(
            f"run {first.run_id} starts with {first.event_type}, not task_submitted; "
            "runs that start with attempt_started (retries) arrive with B-25"
        )
    return event


def _call_log_key(submitted: TaskSubmitted) -> CallLogKey:
    """Return the key under which the LLM call log keeps the calls of the run.

    The rule is the engine's (`orchestrator.engine._run_key`); this is the only place in
    the read model that repeats it. A run of a sweep is logged under its sweep, its
    repetition and its start number, which its `task_submitted` records (no start number
    for a first start). A run outside a sweep is logged as a sweep of its own, named by
    its run id, with repetition 1 and no start number.

    A run of a sweep started again with the same key (sweep, task, variant, repetition,
    start number) is a new run with a new run id, but its calls go to the same place:
    answered steps are taken from the log, new ones are added to it. Both runs therefore
    show the same tokens: the sum under the key at the moment of the read, including what
    the other run spent.
    """
    ids = submitted.ids
    if submitted.sweep_id is None:
        return (ids.run_id, ids.task_id, submitted.variant, 1, None)
    return (
        submitted.sweep_id,
        ids.task_id,
        submitted.variant,
        submitted.repetition,
        submitted.start,
    )


def _summary_fields(
    start: TaskSubmitted, events: list[Event], title: str, tokens: dict[str, int]
) -> dict[str, Any]:
    """Return the fields of `RunSummary` for the stored events of one run."""
    # read_event refuses an unknown event type with ValueError; a KeyError from the table
    # would look like an unknown run to the caller of get_run.
    last_event = read_event(events[-1])
    return {
        "run_id": start.ids.run_id,
        "task_title": title,
        "variant": start.variant,
        "state": STATE_AFTER_EVENT[last_event.event_type],
        "tokens_used": sum(tokens.values()),
        "started_at": datetime.fromisoformat(events[0].created_at),
    }


def _task_title(store: ArtifactStore, task_hash: str) -> str:
    """Return the first line of the stored task's text that is not blank, cut to 80 chars."""
    task = _STORED_TASK.validate_json(_artifact_text(store, task_hash))
    text = task.specification if isinstance(task, TaskSpec) else task.text
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:TITLE_CHARS]
    return ""


def _artifact_text(store: ArtifactStore, artifact_hash: str) -> str:
    """Return the text of an artifact that an event names.

    The store raises KeyError for a missing artifact. Here that would look like an unknown
    run to the caller of get_run, so a missing artifact raises RuntimeError instead.
    """
    try:
        return store.get_text(artifact_hash)
    except KeyError:
        raise RuntimeError(
            f"artifact {artifact_hash} is named by an event but missing from the store"
        ) from None


def _tokens_per_role(conn: sqlite3.Connection) -> dict[CallLogKey, dict[str, int]]:
    """Return the tokens of every run in the call log, by role in order of first use.

    Counted like the gateway's ledger: input plus output tokens of every billed attempt.
    That is every response, and every failed attempt whose usage was stored.
    """
    query = (
        "SELECT sweep_id, task_id, variant, repetition, start, role, "
        "sum(input_tokens + output_tokens) AS tokens FROM llm_calls "
        "WHERE input_tokens IS NOT NULL "
        "GROUP BY sweep_id, task_id, variant, repetition, start, role ORDER BY min(seq)"
    )
    tokens: dict[CallLogKey, dict[str, int]] = {}
    for row in conn.execute(query):
        key = tuple(row[name] for name in ("sweep_id", "task_id", "variant", "repetition", "start"))
        tokens.setdefault(key, {})[row["role"]] = row["tokens"]
    return tokens


def _provenance(
    conn: sqlite3.Connection, last_revision: RevisionCreated | None, tokens: dict[str, int]
) -> dict[str, Any]:
    """Return model id and prompt version of the call that wrote the last revision, and tokens.

    Model id and prompt version are None for a run without a revision.
    """
    model_id = prompt_version = None
    if last_revision is not None:
        query = "SELECT model_id, prompt_version FROM llm_calls WHERE call_id = ?"
        row = conn.execute(query, (last_revision.llm_call_id,)).fetchone()
        if row is None:
            raise RuntimeError(
                f"revision {last_revision.revision} of run {last_revision.ids.run_id} names "
                f"LLM call {last_revision.llm_call_id}, which is not in the call log"
            )
        model_id, prompt_version = row["model_id"], row["prompt_version"]
    return {"model_id": model_id, "prompt_version": prompt_version, "tokens": tokens}
