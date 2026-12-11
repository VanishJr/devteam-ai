"""Tests for devteam.llm.call_log: what is stored per attempt and how it is read (B-15).

The tests of the gateway show how the log is used: every attempt written, reuse, resume.
"""

import hashlib
import json
import sqlite3

import pytest
from pydantic import ValidationError

from devteam.llm.call_log import (
    HASHED_COLUMNS,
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
    assert set(row.keys()) == {"seq", "call_id", *HASHED_COLUMNS}  # every other column counts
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
    columns = ("seq", "call_id", *HASHED_COLUMNS)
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
