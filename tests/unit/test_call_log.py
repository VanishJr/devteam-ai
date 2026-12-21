"""Tests for devteam.llm.call_log: what is stored per attempt and how it is read (B-15).

The tests of the gateway show how the log is used: every attempt written, reuse, resume.
The last part is about the start number of a run of a sweep (B-18, migration 3).
"""

import hashlib
import json
import sqlite3

import pytest
from pydantic import ValidationError

from devteam.llm.call_log import (
    HASHED_COLUMNS,
    LATER_COLUMNS,
    CallLog,
    ResumeMismatchError,
    RunKey,
    read_calls,
    verify_calls,
)
from devteam.llm.client import LLMRequest, LLMResponse, RequestPart, TokenUsage
from devteam.llm.gateway import ProviderError, TransientProviderError
from devteam.storage import db

NOW = "2026-12-07T10:00:00.000000+00:00"
RUN = RunKey(sweep_id="sweep-1", task_id="11", variant="team", repetition=3)
# The shape of the Claude adapter's call_parameters; the log does not know the keys.
PARAMETERS = {
    "provider": "anthropic",
    "model": "claude-haiku-5-5",
    "effort": "medium",
    "thinking": "adaptive",
    "sdk_max_retries": 0,
    "timeout_s": 600.0,
}
REQUEST = LLMRequest(
    role="tester",
    call_kind="change_request",
    prompt_version="v3",
    parts=[
        RequestPart(origin="template", text="Write a change request."),
        RequestPart(origin="task_field", text="Return the sum of two numbers."),
        RequestPart(origin="model_output", text="def add(a, b): return a - b"),
        RequestPart(origin="sandbox_output", text="AssertionError: add(1, 2) == -1"),
    ],
    output_schema={"type": "object", "properties": {"summary": {"type": "string"}}},
)
RESPONSE = LLMResponse(
    text='{"summary": "add subtracts"}',
    usage=TokenUsage(input_tokens=300, output_tokens=40, cached_input_tokens=0),
    model_id="claude-haiku-5-5-20261101",
    stop="end",
)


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
    return CallLog(conn, RUN, PARAMETERS, clock=lambda: NOW)


def _transient(log: CallLog, step: int) -> str:
    error = TransientProviderError("rate limited")
    return log.record_failure(step, REQUEST, 700, error, transient=True)


# --- every attempt is stored with what the criterion names ------------------------------


def test_an_attempt_is_stored_with_model_parameters_prompt_usage_time_and_tagged_parts(conn, log):
    call_id = log.record_response(1, REQUEST, 700, RESPONSE)

    [call] = read_calls(conn, RUN.sweep_id)
    assert call.call_id == call_id
    assert (call.run, call.step, call.attempt, call.outcome) == (RUN, 1, 1, "response")
    assert call.response.model_id == "claude-haiku-5-5-20261101"  # as the provider returned it
    assert call.parameters == PARAMETERS  # model, effort level and the rest of the adapter
    assert call.request.prompt_version == "v3"
    assert call.response.usage == RESPONSE.usage
    assert call.created_at == NOW
    assert [(part.origin, part.text) for part in call.request.parts] == [
        (part.origin, part.text) for part in REQUEST.parts
    ]
    assert (call.request, call.max_output_tokens, call.response) == (REQUEST, 700, RESPONSE)


def test_a_failed_attempt_is_stored_without_usage(conn, log):
    error = ProviderError("invalid x-api-key")
    log.record_failure(1, REQUEST, 700, error, transient=False)

    [call] = read_calls(conn, RUN.sweep_id)
    assert (call.outcome, call.response) == ("fatal_error", None)
    assert call.error == "ProviderError: invalid x-api-key"
    assert call.usage is None
    usage = conn.execute("SELECT input_tokens, output_tokens, cached_input_tokens FROM llm_calls")
    assert tuple(usage.fetchone()) == (None, None, None)
    assert log.billed_usage(1) == []


def test_a_failed_attempt_that_was_billed_is_stored_with_its_usage(conn, log):
    # An adapter reports a stop reason it does not know: the response was billed anyway.
    billed = TokenUsage(input_tokens=50, output_tokens=12, cached_input_tokens=0)
    error = ProviderError("unknown stop reason 'paused'")
    log.record_failure(1, REQUEST, 700, error, transient=False, usage=billed)

    [call] = read_calls(conn, RUN.sweep_id)
    assert (call.outcome, call.response, call.usage) == ("fatal_error", None, billed)
    usage = conn.execute("SELECT input_tokens, output_tokens, cached_input_tokens FROM llm_calls")
    assert tuple(usage.fetchone()) == (50, 12, 0)
    assert verify_calls(conn) == []  # the usage is part of the call id


def test_billed_usage_returns_every_billed_attempt_of_one_step_of_one_run(conn, log):
    billed = TokenUsage(input_tokens=50, output_tokens=12)
    _transient(log, 1)  # not billed
    log.record_failure(1, REQUEST, 700, ProviderError("unknown"), transient=False, usage=billed)
    log.record_response(1, REQUEST, 700, RESPONSE)
    log.record_response(2, REQUEST, 700, RESPONSE)
    other_run = CallLog(conn, RUN.model_copy(update={"repetition": 4}), PARAMETERS)
    other_run.record_response(1, REQUEST, 700, RESPONSE)

    assert log.billed_usage(1) == [
        ("tester", "change_request", billed),
        ("tester", "change_request", RESPONSE.usage),
    ]
    assert log.billed_usage(2) == [("tester", "change_request", RESPONSE.usage)]
    assert log.billed_usage(3) == []


def test_attempt_numbers_go_on_within_a_step_and_start_again_at_the_next_step(conn, log):
    _transient(log, 1)
    _transient(log, 1)
    log.record_response(1, REQUEST, 700, RESPONSE)
    log.record_response(2, REQUEST, 700, RESPONSE)

    places = [(call.step, call.attempt) for call in read_calls(conn, RUN.sweep_id)]
    assert places == [(1, 1), (1, 2), (1, 3), (2, 1)]


def test_a_step_that_has_its_response_takes_no_further_attempt(conn, log):
    log.record_response(1, REQUEST, 700, RESPONSE)

    with pytest.raises(RuntimeError, match="already has a response"):
        log.record_response(1, REQUEST, 700, RESPONSE)
    with pytest.raises(RuntimeError, match="already has a response"):
        _transient(log, 1)

    assert len(read_calls(conn, RUN.sweep_id)) == 1
    assert not conn.in_transaction


def test_parameters_are_stored_as_json_and_must_be_json(conn):
    with pytest.raises(TypeError):
        CallLog(conn, RUN, PARAMETERS | {"client": object()})
    with pytest.raises(TypeError, match="mapping"):
        CallLog(conn, RUN, [("provider", "anthropic")])


@pytest.mark.parametrize(
    "field", [{"sweep_id": ""}, {"task_id": ""}, {"variant": ""}, {"repetition": 0}]
)
def test_a_run_key_needs_every_part(field):
    with pytest.raises(ValidationError):
        RunKey(**(RUN.model_dump() | field))


def test_text_with_half_a_character_comes_back_unchanged(conn, log):
    # Model output can contain this; a TEXT column refuses it (see artifacts.py).
    request = REQUEST.model_copy(
        update={"parts": [RequestPart(origin="model_output", text="x = '\ud83d'")]}
    )
    response = RESPONSE.model_copy(update={"text": "y = '\udc00'"})
    log.record_response(1, request, 700, response)
    log.record_failure(2, request, 700, ProviderError("bad '\ud83d'"), transient=False)

    calls = read_calls(conn, RUN.sweep_id)
    assert (calls[0].request, calls[0].response) == (request, response)
    assert calls[1].error == "ProviderError: bad '\\ud83d'"
    assert verify_calls(conn) == []


# --- reuse ------------------------------------------------------------------------------


def test_a_response_is_found_only_for_its_own_step(log):
    _transient(log, 1)
    assert log.response_for(1, REQUEST) is None  # a failed attempt is never reused

    call_id = log.record_response(1, REQUEST, 700, RESPONSE)

    found = log.response_for(1, REQUEST)
    assert (found.call_id, found.response) == (call_id, RESPONSE)
    assert log.response_for(2, REQUEST) is None


def test_a_response_is_not_reused_for_other_parameters(conn, log):
    log.record_response(1, REQUEST, 700, RESPONSE)
    other_effort = CallLog(conn, RUN, PARAMETERS | {"effort": "high"})

    with pytest.raises(ResumeMismatchError, match="another parameters"):
        other_effort.response_for(1, REQUEST)


@pytest.mark.parametrize(
    "change",
    [
        {"role": "coder"},
        {"call_kind": "dispute"},
        {"prompt_version": "v4"},
        {"parts": [RequestPart(origin="template", text="Write a change request!")]},
        {"output_schema": None},
    ],
)
def test_a_response_is_not_reused_for_another_request(log, change):
    log.record_response(1, REQUEST, 700, RESPONSE)

    with pytest.raises(ResumeMismatchError, match=f"another {next(iter(change))}"):
        log.response_for(1, REQUEST.model_copy(update=change))


# --- the call id ------------------------------------------------------------------------


def test_call_id_is_the_sha256_of_the_documented_canonical_form(conn, log):
    call_id = log.record_response(1, REQUEST, 700, RESPONSE)

    row = conn.execute("SELECT * FROM llm_calls").fetchone()
    # Every other column counts; a later column only when it is set. A first start has none.
    assert set(row.keys()) == {"seq", "call_id", *HASHED_COLUMNS, *LATER_COLUMNS}
    assert [row[name] for name in LATER_COLUMNS] == [None]
    canonical = json.dumps(
        {name: row[name] for name in HASHED_COLUMNS}, sort_keys=True, separators=(",", ":")
    )
    assert call_id == hashlib.sha256(canonical.encode("ascii")).hexdigest()


def test_two_attempts_never_share_an_id(conn, log):
    ids = {_transient(log, 1), _transient(log, 1), log.record_response(1, REQUEST, 700, RESPONSE)}

    assert len(ids) == 3


def test_a_row_changed_outside_the_application_is_detected(db_path, conn, log):
    log.record_response(1, REQUEST, 700, RESPONSE)
    changed = log.record_response(2, REQUEST, 700, RESPONSE)
    assert verify_calls(conn) == []

    plain = sqlite3.connect(db_path)
    plain.execute("DROP TRIGGER llm_calls_no_update")
    plain.execute(
        "UPDATE llm_calls SET response_text = ? WHERE call_id = ?", ('"import os"', changed)
    )
    plain.commit()
    plain.close()

    assert verify_calls(conn) == [changed]


# --- the leak audit can read the log ----------------------------------------------------


def test_the_leak_audit_reads_every_attempt_of_a_sweep_with_its_tagged_parts(db_path, log, conn):
    _transient(log, 1)
    log.record_response(1, REQUEST, 700, RESPONSE)
    other_sweep = RunKey(**(RUN.model_dump() | {"sweep_id": "sweep-2"}))
    CallLog(conn, other_sweep, PARAMETERS).record_response(1, REQUEST, 700, RESPONSE)

    reader = sqlite3.connect(db_path)  # a plain connection: no settings of ours
    calls = read_calls(reader, "sweep-1")
    reader.close()

    assert [(call.step, call.attempt, call.outcome) for call in calls] == [
        (1, 1, "transient_error"),
        (1, 2, "response"),
    ]
    for call in calls:
        assert [part.origin for part in call.request.parts] == [
            "template",
            "task_field",
            "model_output",
            "sandbox_output",
        ]
    assert calls[1].response.text == RESPONSE.text


# --- append-only ------------------------------------------------------------------------


def _copy_of_row(source_seq: int, **changed: str) -> str:
    """SQL that inserts a copy of row `source_seq` with some columns changed, as a replace."""
    columns = ("seq", "call_id", *HASHED_COLUMNS, *LATER_COLUMNS)
    values = ", ".join(changed.get(name, name) for name in columns)
    return (
        f"INSERT OR REPLACE INTO llm_calls ({', '.join(columns)}) "
        f"SELECT {values} FROM llm_calls WHERE seq = {source_seq}"
    )


NEW_ID = "'" + "e" * 64 + "'"


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE llm_calls SET response_text = '\"import os\"'",
        "UPDATE llm_calls SET seq = 99 WHERE seq = 2",
        "DELETE FROM llm_calls",
        "DELETE FROM llm_calls WHERE outcome = 'transient_error'",
        "INSERT OR REPLACE INTO llm_calls SELECT * FROM llm_calls WHERE seq = 2",
        _copy_of_row(2, call_id=NEW_ID, step="step + 5"),  # same seq, which is the rowid
        _copy_of_row(2, seq="NULL", step="step + 5"),  # same call id
        _copy_of_row(1, seq="NULL", call_id=NEW_ID),  # same place of an attempt
        _copy_of_row(2, seq="NULL", call_id=NEW_ID, attempt="attempt + 5"),  # second response
    ],
)
def test_update_delete_and_replace_on_llm_calls_are_rejected_by_the_database(
    db_path, conn, log, statement
):
    _transient(log, 1)
    log.record_response(1, REQUEST, 700, RESPONSE)
    before = read_calls(conn, RUN.sweep_id)
    plain = sqlite3.connect(db_path)  # plain SQL, none of our code in between
    plain.execute("PRAGMA foreign_keys = ON")

    with pytest.raises(sqlite3.IntegrityError, match="llm_calls is append-only"):
        plain.execute(statement)
    plain.rollback()
    plain.close()

    assert read_calls(conn, RUN.sweep_id) == before
    assert verify_calls(conn) == []


# --- the start number of a run of a sweep (B-18, migration 3) -----------------------------

# RUN is a first start: it has no start number. These replace a voided run.
START_2 = RUN.model_copy(update={"start": 2})
START_3 = RUN.model_copy(update={"start": 3})
# The id that the code before migration 3 gave the row of `RUN`, step 1, written at `NOW`.
ID_BEFORE_MIGRATION_3 = "7d87f652de20983278049018f927a8810caa7f629bd376a07179f0fa22a6f9fd"


def _log_of(conn, run: RunKey) -> CallLog:
    return CallLog(conn, run, PARAMETERS, clock=lambda: NOW)


@pytest.mark.parametrize(("voided", "again"), [(RUN, START_2), (START_2, START_3)])
def test_a_new_start_finds_no_answer_and_no_usage_of_the_start_before(conn, voided, again):
    first, second = _log_of(conn, voided), _log_of(conn, again)
    first.record_response(1, REQUEST, 700, RESPONSE)

    assert second.response_for(1, REQUEST) is None
    assert second.billed_usage(1) == []  # the ledger of the new start begins at zero

    second.record_response(1, REQUEST, 700, RESPONSE)  # one response per step of each start

    answers = [log.response_for(1, REQUEST) for log in (first, second)]
    assert [answer.run for answer in answers] == [voided, again]
    assert answers[0].call_id != answers[1].call_id
    assert (
        first.billed_usage(1)
        == second.billed_usage(1)
        == [("tester", "change_request", RESPONSE.usage)]
    )
    assert verify_calls(conn) == []


def test_a_first_start_finds_no_answer_of_a_later_start(conn):
    _log_of(conn, START_2).record_response(1, REQUEST, 700, RESPONSE)

    first = _log_of(conn, RUN)
    assert first.response_for(1, REQUEST) is None
    assert first.billed_usage(1) == []


def test_a_step_of_a_later_start_that_has_its_response_takes_no_further_attempt(conn):
    log = _log_of(conn, START_2)
    log.record_response(1, REQUEST, 700, RESPONSE)

    with pytest.raises(RuntimeError, match="already has a response"):
        log.record_response(1, REQUEST, 700, RESPONSE)
    with pytest.raises(RuntimeError, match="already has a response"):
        _transient(log, 1)

    assert len(read_calls(conn, RUN.sweep_id)) == 1


def test_attempt_numbers_of_a_step_go_on_from_one_start_to_the_next(conn):
    first, second = _log_of(conn, RUN), _log_of(conn, START_2)
    _transient(first, 1)
    _transient(first, 1)
    _transient(second, 1)
    second.record_response(1, REQUEST, 700, RESPONSE)
    second.record_response(2, REQUEST, 700, RESPONSE)

    # The sweep id is the same in every start, so the leak audit reads all of them.
    calls = read_calls(conn, RUN.sweep_id)
    assert [(call.run.start, call.step, call.attempt) for call in calls] == [
        (None, 1, 1),
        (None, 1, 2),
        (2, 1, 3),
        (2, 1, 4),
        (2, 2, 1),
    ]
    assert verify_calls(conn) == []


@pytest.mark.parametrize("start", [1, 0, -1])
def test_a_stored_start_number_is_at_least_2(conn, log, start):
    with pytest.raises(ValidationError):  # the first start is "no start number", not 1
        RunKey(**(RUN.model_dump() | {"start": start}))

    log.record_response(1, REQUEST, 700, RESPONSE)
    at_another_step = _copy_of_row(1, seq="NULL", call_id=NEW_ID, step="9", start=str(start))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed: start"):
        conn.execute(at_another_step)  # the database refuses it too


def test_the_start_number_is_part_of_the_call_id_when_it_is_set(conn):
    call_id = _log_of(conn, START_2).record_response(1, REQUEST, 700, RESPONSE)

    row = conn.execute("SELECT * FROM llm_calls").fetchone()
    assert row["start"] == 2
    canonical = json.dumps(
        {name: row[name] for name in (*HASHED_COLUMNS, "start")},
        sort_keys=True,
        separators=(",", ":"),
    )
    assert call_id == hashlib.sha256(canonical.encode("ascii")).hexdigest()


def test_a_first_start_has_the_call_id_it_had_before_the_start_number_existed(conn):
    assert _log_of(conn, RUN).record_response(1, REQUEST, 700, RESPONSE) == ID_BEFORE_MIGRATION_3


def test_a_start_number_changed_outside_the_application_is_detected(db_path, conn):
    later = _log_of(conn, START_2).record_response(1, REQUEST, 700, RESPONSE)
    first = _log_of(conn, RUN).record_response(2, REQUEST, 700, RESPONSE)

    plain = sqlite3.connect(db_path)
    plain.execute("DROP TRIGGER llm_calls_no_update")
    plain.execute("UPDATE llm_calls SET start = NULL WHERE call_id = ?", (later,))
    plain.execute("UPDATE llm_calls SET start = 2 WHERE call_id = ?", (first,))
    plain.commit()
    plain.close()

    assert verify_calls(conn) == [later, first]


def test_a_database_of_version_2_keeps_its_calls_their_ids_and_their_answers(
    db_path, conn, monkeypatch
):
    # A row as version 2 stored it: taken from a current database, without the new column.
    _log_of(conn, RUN).record_response(1, REQUEST, 700, RESPONSE)
    row = dict(conn.execute("SELECT * FROM llm_calls").fetchone())
    assert row.pop("start") is None
    old = db.connect(db_path.with_name("version_2.db"))
    with monkeypatch.context() as patch:  # the code as it was released with version 2
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:2])
        patch.setattr(db, "SCHEMA_VERSION", 2)
        assert db.migrate(old) == 2
    places = ", ".join("?" * len(row))
    old.execute(f"INSERT INTO llm_calls ({', '.join(row)}) VALUES ({places})", [*row.values()])

    assert db.migrate(old) == 3

    assert verify_calls(old) == []
    [call] = read_calls(old, RUN.sweep_id)
    assert (call.call_id, call.run) == (ID_BEFORE_MIGRATION_3, RUN)
    log = _log_of(old, RUN)
    assert log.response_for(1, REQUEST).call_id == ID_BEFORE_MIGRATION_3  # still reused
    with pytest.raises(RuntimeError, match="already has a response"):
        log.record_response(1, REQUEST, 700, RESPONSE)
    log.record_response(2, REQUEST, 700, RESPONSE)  # and the run goes on
    assert _log_of(old, START_2).response_for(1, REQUEST) is None  # a new start is fresh
    old.close()


@pytest.mark.parametrize("run", [RUN, START_2])
def test_the_database_holds_each_start_to_one_response_per_step(db_path, conn, run):
    _log_of(conn, run).record_response(1, REQUEST, 700, RESPONSE)
    second_response = _copy_of_row(1, seq="NULL", call_id=NEW_ID, attempt="attempt + 5")
    in_another_start = _copy_of_row(1, seq="NULL", call_id=NEW_ID, attempt="attempt + 5", start="7")
    plain = sqlite3.connect(db_path)  # plain SQL, none of our code in between

    with pytest.raises(sqlite3.IntegrityError, match="llm_calls is append-only"):
        plain.execute(second_response)
    # Without the trigger, the index alone refuses it.
    plain.execute("DROP TRIGGER llm_calls_no_replace")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        plain.execute(second_response.replace("INSERT OR REPLACE", "INSERT"))
    plain.rollback()  # the trigger is back
    plain.execute(in_another_start)  # a response of another start is not a second response
    plain.rollback()
    plain.close()

    assert len(read_calls(conn, RUN.sweep_id)) == 1
