"""Tests for devteam.storage.event_log: the append-only, hash-chained event log (B-11)."""

import hashlib
import sqlite3

import pytest

from devteam.storage import db
from devteam.storage.event_log import GENESIS_HASH, EventLog, canonical_json, event_hash

FIXED_TIME = "2026-12-05T12:00:00.000000+00:00"
GUARDS = ("events_no_update", "events_no_delete", "events_no_replace")


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "devteam.db"


@pytest.fixture
def conn(db_path):
    connection = db.connect(db_path)
    db.migrate(connection)
    yield connection
    connection.close()


@pytest.fixture
def log(conn):
    return EventLog(conn, clock=lambda: FIXED_TIME)


@pytest.fixture
def three_events(log):
    """A log with three events of one run."""
    return [
        log.append("task_submitted", {"title": "add two numbers"}, run_id="run-1"),
        log.append("revision_created", {"revision": 1}, run_id="run-1"),
        log.append("run_ready_for_review", run_id="run-1"),
    ]


def _edit_outside_the_application(db_path, statement: str, values: tuple = ()) -> None:
    """Change the file the way someone with a SQLite shell could: drop the guards, then edit."""
    plain = sqlite3.connect(db_path)
    for trigger in GUARDS:
        plain.execute(f"DROP TRIGGER {trigger}")
    plain.execute(statement, values)
    plain.commit()
    plain.close()


# --- Events are appended with the hash of the previous event ---------------------------


def test_event_is_appended_with_the_hash_of_the_previous_event(log, three_events):
    first, second, third = three_events

    assert [event.seq for event in three_events] == [1, 2, 3]
    assert first.prev_hash == GENESIS_HASH
    assert second.prev_hash == first.hash
    assert third.prev_hash == second.hash
    assert len({event.hash for event in three_events}) == 3
    assert log.read_all() == three_events  # what append returns is what is stored
    assert log.head() == (3, third.hash)


def test_head_of_an_empty_log_is_the_genesis_hash(log):
    assert log.head() == (0, GENESIS_HASH)
    assert log.read_all() == []


def test_hash_is_the_sha256_of_the_documented_canonical_form(log):
    event = log.append("revision_created", {"revision": 1, "artifact": "abc"}, run_id="run-1")

    canonical = (
        '{"attempt_id":null,"created_at":"2026-12-05T12:00:00.000000+00:00",'
        '"event_type":"revision_created","parent_attempt_id":null,'
        '"payload":"{\\"artifact\\":\\"abc\\",\\"revision\\":1}",'
        f'"prev_hash":"{GENESIS_HASH}","project_id":null,"retry_from_seq":null,'
        '"run_id":"run-1","seq":1,"task_id":null}'
    )
    assert event.hash == hashlib.sha256(canonical.encode("ascii")).hexdigest()


def test_payload_key_order_does_not_change_the_canonical_form():
    assert canonical_json({"b": 1, "a": [2, 3]}) == canonical_json({"a": [2, 3], "b": 1})
    assert canonical_json({"b": 1, "a": [2, 3]}) == '{"a":[2,3],"b":1}'


def test_events_of_several_runs_share_one_chain(log):
    a1 = log.append("task_submitted", run_id="run-a")
    b1 = log.append("task_submitted", run_id="run-b")
    a2 = log.append("revision_created", run_id="run-a")

    assert (b1.prev_hash, a2.prev_hash) == (a1.hash, b1.hash)
    assert log.read_run("run-a") == [a1, a2]
    assert log.read_run("run-b") == [b1]
    assert log.read_run("run-unknown") == []
    assert log.read_all() == [a1, b1, a2]
    assert log.verify().ok


def test_reading_one_run_needs_a_run_id(log, three_events):
    with pytest.raises(TypeError, match="read_all"):
        log.read_run(None)  # must not quietly return every run


def test_event_carries_the_ids_b10_needs(log):
    start = log.append("task_submitted", project_id="p-1", task_id="t-1", attempt_id="a-1",
                       run_id="r-1")  # fmt: skip
    retry = log.append(
        "attempt_started_from_checkpoint",
        project_id="p-1",
        task_id="t-1",
        attempt_id="a-2",
        parent_attempt_id="a-1",
        run_id="r-2",
        retry_from_seq=start.seq,
    )

    stored = log.read_run("r-2")[0]
    assert stored == retry
    assert (stored.project_id, stored.task_id, stored.attempt_id) == ("p-1", "t-1", "a-2")
    assert (stored.parent_attempt_id, stored.run_id, stored.retry_from_seq) == ("a-1", "r-2", 1)
    assert (start.parent_attempt_id, start.retry_from_seq) == (None, None)


def test_a_retry_must_start_from_an_earlier_event(log, three_events):
    with pytest.raises(sqlite3.IntegrityError, match="retry_from_seq < seq"):
        log.append("attempt_started_from_checkpoint", retry_from_seq=99)
    with pytest.raises(sqlite3.IntegrityError, match="retry_from_seq < seq"):
        log.append("attempt_started_from_checkpoint", retry_from_seq=4)  # its own seq

    assert log.read_all() == three_events
    assert log.append("task_submitted").seq == 4  # the failed appends left no open transaction


def test_created_at_is_read_while_the_write_lock_is_held(conn):
    # Otherwise a writer that waited for the lock would store an older time under a newer seq.
    in_transaction = []
    log = EventLog(conn, clock=lambda: in_transaction.append(conn.in_transaction) or FIXED_TIME)

    log.append("task_submitted")

    assert in_transaction == [True]


def test_a_failed_commit_does_not_leave_the_database_locked(db_path, conn, log, three_events):
    conn.execute("PRAGMA busy_timeout = 50")
    reader = sqlite3.connect(db_path)
    unfinished_read = reader.execute("SELECT * FROM events")
    unfinished_read.fetchone()  # the reader now holds its read lock

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        log.append("run_exported", run_id="run-1")
    unfinished_read.close()
    reader.close()

    assert not conn.in_transaction
    assert log.append("run_exported", run_id="run-1").seq == 4


def test_non_ascii_payload_is_stored_and_verifies(log):
    payload = {"text": "größer – 大きい 🙂", "broken": "\ud83d"}  # the last one is half a character

    log.append("plan_created", payload)

    assert log.read_all()[0].payload == payload
    assert log.verify().ok


def test_values_sqlite_would_store_differently_are_rejected(log):
    with pytest.raises(TypeError, match="task_id"):
        log.append("task_submitted", task_id=17)  # an MBPP task id must be passed as "17"
    with pytest.raises(TypeError, match="retry_from_seq"):
        log.append("task_submitted", retry_from_seq=True)
    with pytest.raises(TypeError, match="event_type"):
        log.append("")
    with pytest.raises(TypeError, match="payload"):
        log.append("task_submitted", ["not", "an", "object"])
    with pytest.raises(ValueError, match="Out of range float"):
        log.append("task_submitted", {"score": float("nan")})

    assert log.read_all() == []


# --- A verify function detects a modified row -------------------------------------------


def test_verify_accepts_an_untouched_log(log, three_events):
    check = log.verify()

    assert check.ok
    assert check.events_checked == 3
    assert check.head_hash == three_events[-1].hash
    assert (check.bad_seq, check.problem) == (None, None)


def test_verify_accepts_an_empty_log(log):
    assert log.verify() == log.verify((0, GENESIS_HASH))
    assert log.verify().ok
    assert log.verify().head_hash == GENESIS_HASH


@pytest.mark.parametrize(
    "change",
    [
        "payload = '{\"revision\":2}'",
        "event_type = 'run_failed'",
        "run_id = 'run-2'",
        "task_id = 't-9'",
        "created_at = '2020-01-01T00:00:00.000000+00:00'",
        "retry_from_seq = 1",
    ],
)
def test_verify_detects_a_modified_row(db_path, log, three_events, change):
    _edit_outside_the_application(db_path, f"UPDATE events SET {change} WHERE seq = 2")

    check = log.verify()

    assert not check.ok
    assert check.bad_seq == 2
    assert check.events_checked == 1
    assert "does not match its hash" in check.problem


def test_verify_detects_a_modified_row_whose_hash_was_recomputed(db_path, conn, log, three_events):
    row = dict(conn.execute("SELECT * FROM events WHERE seq = 2").fetchone())
    row["payload"] = '{"revision":2}'
    _edit_outside_the_application(
        db_path,
        "UPDATE events SET payload = ?, hash = ? WHERE seq = 2",
        (row["payload"], event_hash(row)),
    )

    check = log.verify()

    assert not check.ok
    assert check.bad_seq == 3  # row 2 is consistent again, but row 3 still names the old hash
    assert "prev_hash" in check.problem


def test_verify_reports_a_row_sqlite_cannot_read(db_path, log, three_events):
    _edit_outside_the_application(
        db_path, "UPDATE events SET run_id = CAST(x'ff' AS TEXT) WHERE seq = 2"
    )

    check = log.verify()  # reports the row instead of raising

    assert not check.ok
    assert check.bad_seq == 2
    assert "cannot be read" in check.problem


# --- The chain is checked on the same rows that the events are read from ----------------


def test_read_verified_returns_the_events_with_the_check_of_the_chain(log, three_events):
    check, events = log.read_verified()

    assert check == log.verify()
    assert events == log.read_all() == three_events


def test_read_verified_of_an_empty_log_passes_with_no_event(log):
    check, events = log.read_verified()

    assert check == log.verify()
    assert check.ok
    assert events == []


def test_read_verified_returns_no_event_when_the_chain_is_broken(db_path, log, three_events):
    _edit_outside_the_application(db_path, "UPDATE events SET payload = '{}' WHERE seq = 2")

    check, events = log.read_verified()

    assert check == log.verify()
    assert (check.ok, check.bad_seq, check.events_checked) == (False, 2, 1)
    assert events == []


def test_read_verified_reads_the_table_once(conn, three_events):
    # One statement sees one state of the database, so a check and a reading that share it
    # cannot disagree about the rows.
    statements = []
    conn.set_trace_callback(statements.append)

    EventLog(conn).read_verified()

    conn.set_trace_callback(None)
    assert statements == ["SELECT * FROM events ORDER BY seq"]


def test_read_verified_does_not_quote_a_row_sqlite_cannot_read(db_path, log, three_events):
    _edit_outside_the_application(
        db_path,
        "UPDATE events SET run_id = CAST(x'736563726574ff' AS TEXT) WHERE seq = 2",  # secret
    )

    check, events = log.read_verified()

    assert (check.ok, check.bad_seq, events) == (False, 2, [])
    assert check.problem == "the event after seq 1 cannot be read by SQLite"
    assert "secret" in log.verify().problem  # `verify` repeats SQLite's text


def test_verify_detects_a_deleted_event(db_path, log, three_events):
    _edit_outside_the_application(db_path, "DELETE FROM events WHERE seq = 2")

    check = log.verify()

    assert not check.ok
    assert check.bad_seq == 3
    assert "missing" in check.problem


def test_verify_detects_a_removed_run(db_path, log):
    log.append("task_submitted", run_id="run-a")
    log.append("task_submitted", run_id="run-b")
    log.append("run_failed", run_id="run-b")
    log.append("run_ready_for_review", run_id="run-a")
    _edit_outside_the_application(db_path, "DELETE FROM events WHERE run_id = 'run-b'")

    assert not log.verify().ok


def test_verify_with_a_recorded_head_detects_a_cut_off_end(db_path, log, three_events):
    recorded = log.head()
    _edit_outside_the_application(db_path, "DELETE FROM events WHERE seq = 3")

    assert log.verify().ok  # the two events that are left still form a valid chain
    check = log.verify(recorded)
    assert not check.ok
    assert check.bad_seq == 3
    assert "recorded head" in check.problem


def test_verify_with_a_recorded_head_still_passes_after_later_appends(log, three_events):
    recorded = log.head()
    log.append("run_exported", run_id="run-1")

    check = log.verify(recorded)

    assert check.ok
    assert check.events_checked == 4


# --- UPDATE and DELETE on events are rejected by the database ---------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE events SET payload = '{}' WHERE seq = 2",
        "UPDATE events SET hash = prev_hash WHERE seq = 3",
        "DELETE FROM events WHERE seq = 2",
        "DELETE FROM events",
        "INSERT OR REPLACE INTO events (seq, event_type, payload, created_at, prev_hash, hash) "
        "SELECT seq, 'replaced', payload, created_at, prev_hash, hash FROM events WHERE seq = 2",
        "INSERT OR REPLACE INTO events (seq, event_type, payload, created_at, prev_hash, hash) "
        "SELECT 4, 'replaced', payload, created_at, prev_hash, hash FROM events WHERE seq = 3",
    ],
)
def test_update_and_delete_on_events_are_rejected_by_the_database(
    db_path, log, three_events, statement
):
    plain = sqlite3.connect(db_path)  # plain SQL, none of our code in between

    with pytest.raises(sqlite3.IntegrityError, match="events is append-only"):
        plain.execute(statement)
    plain.rollback()
    plain.close()

    assert log.read_all() == three_events
    assert log.verify().ok
