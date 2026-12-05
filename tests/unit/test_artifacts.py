"""Tests for devteam.storage.artifacts: the content-addressed artifact store (B-11)."""

import hashlib
import sqlite3
from pathlib import Path

import pytest

from devteam.storage import db
from devteam.storage.artifacts import ArtifactCorruptedError, ArtifactStore

CODE = "def add(a, b):\n    return a + b\n"
OTHER_HASH = "f" * 64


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
def store(conn):
    return ArtifactStore(conn)


def _count(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# --- Artifacts are stored by content hash -----------------------------------------------


def test_artifact_is_stored_by_content_hash(store):
    artifact_hash = store.put(CODE)

    assert artifact_hash == hashlib.sha256(CODE.encode("utf-8")).hexdigest()
    assert store.get(artifact_hash) == CODE.encode("utf-8")
    assert store.get_text(artifact_hash) == CODE


def test_storing_the_same_content_twice_creates_one_entry(conn, store):
    first = store.put(CODE)
    second = store.put(CODE)
    as_bytes = store.put(CODE.encode("utf-8"))

    assert first == second == as_bytes
    assert _count(conn, "artifacts") == 1


def test_different_content_creates_different_entries(conn, store):
    assert store.put(CODE) != store.put(CODE + "\n")
    assert _count(conn, "artifacts") == 2


def test_non_ascii_text_and_raw_bytes_come_back_unchanged(store):
    text = "# größer – 大きい 🙂\n"
    raw = bytes(range(256))

    assert store.get_text(store.put(text)) == text
    assert store.get(store.put(raw)) == raw


def test_an_unknown_hash_raises_key_error(store):
    with pytest.raises(KeyError):
        store.get("0" * 64)
    with pytest.raises(KeyError):
        store.llm_calls("0" * 64)  # "no such artifact" is not "no model produced it"


def test_text_with_half_a_character_is_stored_like_the_event_log_does(store):
    text = "x = '\ud83d'\n"  # model output can contain this; strict UTF-8 refuses it

    assert store.get_text(store.put(text, llm_call_id="call-1")) == text


@pytest.mark.parametrize("not_content", [5, True, None, ["a"], Path("stdout.log")])
def test_only_text_and_bytes_can_be_stored(conn, store, not_content):
    with pytest.raises(TypeError, match="content must be str or bytes"):
        store.put(not_content)

    assert _count(conn, "artifacts") == 0


# --- An artifact produced by a model links to the LLM call that produced it -------------


def test_artifact_produced_by_a_model_links_to_its_llm_call(store):
    artifact_hash = store.put(CODE, llm_call_id="call-1")

    assert store.llm_calls(artifact_hash) == ["call-1"]


def test_an_artifact_no_model_produced_has_no_llm_call(store):
    artifact_hash = store.put("2 passed in 0.01s\n")

    assert store.llm_calls(artifact_hash) == []


def test_the_same_content_from_two_llm_calls_keeps_both_links(conn, store):
    first = store.put(CODE, llm_call_id="call-1")
    second = store.put(CODE, llm_call_id="call-2")
    store.put(CODE, llm_call_id="call-1")  # the same call again adds nothing
    store.put(CODE)  # and neither does storing it without a call

    assert first == second
    assert _count(conn, "artifacts") == 1
    assert store.llm_calls(first) == ["call-1", "call-2"]


def test_an_empty_llm_call_id_is_rejected(conn, store):
    with pytest.raises(TypeError, match="llm_call_id"):
        store.put(CODE, llm_call_id="")

    assert _count(conn, "artifacts") == 0


# --- UPDATE and DELETE on artifacts are rejected by the database ------------------------


@pytest.mark.parametrize(
    ("table", "statement"),
    [
        ("artifacts", "UPDATE artifacts SET content = x'00'"),
        ("artifacts", "UPDATE artifacts SET hash = replace(hash, 'a', 'b')"),
        ("artifacts", "DELETE FROM artifacts"),
        (
            "artifacts",
            "INSERT OR REPLACE INTO artifacts (hash, content, created_at) "
            "SELECT hash, x'00', created_at FROM artifacts",
        ),
        (
            "artifacts",  # aimed at the hidden row number instead of the hash
            "INSERT OR REPLACE INTO artifacts (rowid, hash, content, created_at) "
            f"SELECT rowid, '{OTHER_HASH}', x'00', created_at FROM artifacts",
        ),
        ("artifact_llm_calls", "UPDATE artifact_llm_calls SET llm_call_id = 'call-9'"),
        ("artifact_llm_calls", "DELETE FROM artifact_llm_calls"),
        (
            "artifact_llm_calls",
            "INSERT OR REPLACE INTO artifact_llm_calls (artifact_hash, llm_call_id, created_at) "
            "SELECT artifact_hash, llm_call_id, 'another time' FROM artifact_llm_calls",
        ),
        (
            "artifact_llm_calls",
            "INSERT OR REPLACE INTO artifact_llm_calls "
            "(rowid, artifact_hash, llm_call_id, created_at) "
            "SELECT rowid, artifact_hash, 'call-forged', created_at FROM artifact_llm_calls",
        ),
    ],
)
def test_update_and_delete_on_artifacts_are_rejected_by_the_database(
    db_path, store, table, statement
):
    artifact_hash = store.put(CODE, llm_call_id="call-1")
    plain = sqlite3.connect(db_path)  # plain SQL, none of our code in between
    plain.execute("PRAGMA foreign_keys = ON")  # so that only our triggers can be the reason

    with pytest.raises(sqlite3.IntegrityError, match=f"{table} is append-only"):
        plain.execute(statement)
    plain.rollback()
    plain.close()

    assert store.get_text(artifact_hash) == CODE
    assert store.llm_calls(artifact_hash) == ["call-1"]
    assert store.verify() == []


# --- Content cannot change silently -----------------------------------------------------


def test_content_changed_outside_the_application_is_detected(db_path, store):
    good = store.put("print('untouched')\n")
    changed = store.put(CODE)
    assert store.verify() == []

    plain = sqlite3.connect(db_path)
    plain.execute("DROP TRIGGER artifacts_no_update")
    plain.execute("UPDATE artifacts SET content = ? WHERE hash = ?", (b"import os\n", changed))
    plain.commit()
    plain.close()

    assert store.verify() == [changed]
    with pytest.raises(ArtifactCorruptedError):
        store.get(changed)
    assert store.get_text(good) == "print('untouched')\n"
