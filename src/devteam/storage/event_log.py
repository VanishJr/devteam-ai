"""Append and read events.

Each event stores the hash of the previous one, so any edit to past history is
detectable.

How the hash chain works:

- There is one chain for the whole database, in `seq` order. Events of different runs
  interleave in it. Removing a whole run therefore breaks the chain, and one head hash
  stands for everything written so far (docs/protocol.md, section 9).
- The hash of an event is the SHA-256 of its canonical form: a JSON object with every
  stored column except `hash` itself, keys sorted, no spaces, ASCII only. The payload goes
  in as the exact text stored in the database, so checking never depends on how JSON is
  written a second time.
- `prev_hash` of the first event is `GENESIS_HASH`.
- Stored events can never be hashed again, so this form is fixed for good. If a later
  migration adds a column to `events`, the column joins the canonical form only for events
  where it is set. Old events then keep the form they were hashed with.

The event types belong to `devteam.domain.events` (backlog item B-10). This module stores
the type as text and the payload as JSON and does not interpret either.

Requirements (docs/requirements.md): F9, N3.
"""

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from devteam.storage.db import utc_now, write_transaction

GENESIS_HASH = "0" * 64

# The ID columns every event carries (B-10). All are optional here; which ones an event
# type requires is decided by the event types.
ID_COLUMNS = ("project_id", "task_id", "attempt_id", "parent_attempt_id", "run_id")

# Every column except `hash`. All of them go into the hash.
HASHED_COLUMNS = (
    "seq",
    "event_type",
    *ID_COLUMNS,
    "retry_from_seq",
    "payload",
    "created_at",
    "prev_hash",
)


@dataclass(frozen=True)
class Event:
    """One row of the event log."""

    seq: int  # position in the log: 1, 2, 3, ...
    event_type: str
    payload: dict[str, Any]
    created_at: str  # UTC, ISO 8601
    project_id: str | None
    task_id: str | None
    attempt_id: str | None
    parent_attempt_id: str | None
    run_id: str | None
    retry_from_seq: int | None  # for a retry: the event it started from
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class ChainCheck:
    """The result of `EventLog.verify`."""

    ok: bool
    events_checked: int  # events that passed before the check stopped
    head_hash: str  # hash of the last event that passed
    bad_seq: int | None = None  # the first event that failed
    problem: str | None = None  # what is wrong, in words


def canonical_json(value: Any) -> str:
    """Return the one JSON text we use for `value`: sorted keys, no spaces, ASCII only."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def event_hash(columns: Mapping[str, Any]) -> str:
    """Return the hash of an event from its stored columns (`payload` as stored text)."""
    canonical = canonical_json({name: columns[name] for name in HASHED_COLUMNS})
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


class EventLog:
    """The append-only event log of one database."""

    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], str] = utc_now) -> None:
        """Use `conn`, which must already be migrated. `clock` exists for tests."""
        self._conn = conn
        self._clock = clock

    def append(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        attempt_id: str | None = None,
        parent_attempt_id: str | None = None,
        run_id: str | None = None,
        retry_from_seq: int | None = None,
    ) -> Event:
        """Add one event to the end of the log and return it as stored."""
        columns: dict[str, Any] = {
            "event_type": event_type,
            "project_id": project_id,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "parent_attempt_id": parent_attempt_id,
            "run_id": run_id,
            "retry_from_seq": retry_from_seq,
        }
        _check_types(columns)
        if not isinstance(payload, Mapping | None):
            raise TypeError("the payload of an event must be a JSON object (a dict)")
        columns["payload"] = canonical_json(dict(payload or {}))

        with write_transaction(self._conn):
            columns["created_at"] = self._clock()  # read under the write lock: seq order
            head_seq, head_hash = self.head()
            columns["seq"] = head_seq + 1
            columns["prev_hash"] = head_hash
            columns["hash"] = event_hash(columns)
            names = ", ".join(columns)
            placeholders = ", ".join(f":{name}" for name in columns)
            self._conn.execute(f"INSERT INTO events ({names}) VALUES ({placeholders})", columns)
        return _to_event(columns)

    def head(self) -> tuple[int, str]:
        """Return `seq` and `hash` of the last event, or `(0, GENESIS_HASH)` if empty.

        Closing a sweep records this pair; `verify` can later check that it is still there.
        """
        query = "SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1"
        row = self._conn.execute(query).fetchone()
        return (row["seq"], row["hash"]) if row else (0, GENESIS_HASH)

    def read_all(self) -> list[Event]:
        """Return every event of the log, oldest first."""
        return [_to_event(row) for row in self._conn.execute("SELECT * FROM events ORDER BY seq")]

    def read_run(self, run_id: str) -> list[Event]:
        """Return the events of one run, oldest first."""
        if not isinstance(run_id, str) or not run_id:
            raise TypeError("run_id must be a non-empty string; use read_all for the whole log")
        query = "SELECT * FROM events WHERE run_id = ? ORDER BY seq"
        return [_to_event(row) for row in self._conn.execute(query, (run_id,))]

    def verify(self, recorded_head: tuple[int, str] | None = None) -> ChainCheck:
        """Check the whole chain and report the first event that does not fit.

        An event fails if its `seq` leaves a gap, if its `prev_hash` is not the hash of the
        event before it, if its content no longer matches its own hash, or if SQLite
        cannot read it at all.

        A chain alone cannot show that events were cut off its end, or that the end was
        rewritten with new hashes. Pass a `recorded_head` (an earlier result of `head`) to
        check that too: the event with that `seq` must still have that hash.
        """
        checked, head_hash = 0, GENESIS_HASH
        recorded_seen = recorded_head is None or tuple(recorded_head) == (0, GENESIS_HASH)
        try:
            for row in self._conn.execute("SELECT * FROM events ORDER BY seq"):
                problem = _chain_problem(row, checked, head_hash)
                if problem:
                    return ChainCheck(False, checked, head_hash, row["seq"], problem)
                checked, head_hash = row["seq"], row["hash"]
                if recorded_head is not None and tuple(recorded_head) == (checked, head_hash):
                    recorded_seen = True
        except sqlite3.Error as error:  # for example text that is not valid UTF-8
            problem = f"the event after seq {checked} cannot be read: {error}"
            return ChainCheck(False, checked, head_hash, checked + 1, problem)
        if not recorded_seen:
            problem = "the recorded head is not in the log: its end was removed or rewritten"
            return ChainCheck(False, checked, head_hash, recorded_head[0], problem)
        return ChainCheck(True, checked, head_hash)

    def read_verified(self) -> tuple[ChainCheck, list[Event]]:
        """Read every event once; return the check of the chain and the events it covers.

        `verify` and `read_all` are two reads of the table, and the table can change in
        between. Here the check and the events come from the same rows of one read, so the
        events that are returned are exactly the ones that were checked. The check reports
        what `verify` reports. If it fails, no event is returned.

        The message for a row that SQLite cannot read does not repeat SQLite's text, which
        may quote the row. Raises ValueError or RecursionError for a payload that passes
        the check but is not JSON that Python can read: the application never writes one.
        """
        checked, head_hash = 0, GENESIS_HASH
        rows = []
        try:
            for row in self._conn.execute("SELECT * FROM events ORDER BY seq"):
                problem = _chain_problem(row, checked, head_hash)
                if problem:
                    return ChainCheck(False, checked, head_hash, row["seq"], problem), []
                checked, head_hash = row["seq"], row["hash"]
                rows.append(row)
        except sqlite3.Error:  # for example text that is not valid UTF-8
            problem = f"the event after seq {checked} cannot be read by SQLite"
            return ChainCheck(False, checked, head_hash, checked + 1, problem), []
        return ChainCheck(True, checked, head_hash), [_to_event(row) for row in rows]


def _chain_problem(row: Mapping[str, Any], checked: int, head_hash: str) -> str | None:
    """Say what is wrong with the next row of the chain, or return None if it fits.

    `checked` is the `seq` of the row before it and `head_hash` that row's hash.
    """
    if row["seq"] != checked + 1:
        return f"expected seq {checked + 1}: an event is missing or was inserted"
    if row["prev_hash"] != head_hash:
        return "prev_hash is not the hash of the previous event"
    if event_hash(row) != row["hash"]:
        return "the content of the event does not match its hash"
    return None


def _check_types(columns: Mapping[str, Any]) -> None:
    """Reject values SQLite would store differently from what we hash."""
    if not isinstance(columns["event_type"], str) or not columns["event_type"]:
        raise TypeError("event_type must be a non-empty string")
    for name in ID_COLUMNS:
        if not isinstance(columns[name], str | None):
            raise TypeError(f"{name} must be a string or None, not {columns[name]!r}")
    retry_from_seq = columns["retry_from_seq"]
    if retry_from_seq is not None and type(retry_from_seq) is not int:
        raise TypeError(f"retry_from_seq must be an event seq or None, not {retry_from_seq!r}")


def _to_event(columns: Mapping[str, Any]) -> Event:
    """Build an `Event` from stored columns (a database row or the dict we inserted)."""
    fields = {name: columns[name] for name in (*HASHED_COLUMNS, "hash")}
    fields["payload"] = json.loads(fields["payload"])
    return Event(**fields)
