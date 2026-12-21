"""Tests for devteam.storage.db: the migration step and the stored schema version (B-11)."""

import sqlite3

import pytest

from devteam.storage import db

OUR_TABLES = {"events", "artifacts", "artifact_llm_calls", "llm_calls"}


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "devteam.db"


@pytest.fixture
def conn(db_path):
    connection = db.connect(db_path)
    yield connection
    connection.close()


def _tables(conn) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {row[0] for row in rows}


def _schema(conn) -> list[tuple]:
    rows = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")
    return [tuple(row) for row in rows]


def _add_migration(monkeypatch, script: str) -> int:
    """Pretend the code ships one more migration with the given SQL; return its version."""
    real_read = db._read_script
    version = db.SCHEMA_VERSION + 1
    monkeypatch.setattr(db, "MIGRATIONS", (*db.MIGRATIONS, (version, "next.sql")))
    monkeypatch.setattr(db, "SCHEMA_VERSION", version)
    monkeypatch.setattr(
        db, "_read_script", lambda name: script if name == "next.sql" else real_read(name)
    )
    return version


def test_schema_is_created_by_a_migration_step(conn):
    assert _tables(conn) == set()
    assert db.schema_version(conn) == 0

    assert db.migrate(conn) == db.SCHEMA_VERSION

    assert _tables(conn) == OUR_TABLES
    assert db.schema_version(conn) == db.SCHEMA_VERSION


def test_schema_version_is_stored_in_the_database_file(db_path, conn):
    db.migrate(conn)
    conn.close()

    plain = sqlite3.connect(db_path)  # no code of ours involved
    assert plain.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 3
    plain.close()


def test_migrating_twice_changes_nothing_and_keeps_the_data(conn):
    db.migrate(conn)
    conn.execute("INSERT INTO artifacts (hash, content, created_at) VALUES (?, ?, ?)",
                 ("a" * 64, b"kept", "2026-12-05T00:00:00+00:00"))  # fmt: skip
    schema_before = _schema(conn)

    assert db.migrate(conn) == db.SCHEMA_VERSION

    assert _schema(conn) == schema_before
    assert conn.execute("SELECT content FROM artifacts").fetchone()[0] == b"kept"


def test_migrating_an_up_to_date_database_takes_no_write_lock(db_path, conn):
    db.migrate(conn)
    writer = sqlite3.connect(db_path)
    writer.execute("BEGIN IMMEDIATE")  # someone else is in the middle of a write

    assert db.migrate(conn) == db.SCHEMA_VERSION

    writer.rollback()
    writer.close()


def test_a_later_migration_is_applied_on_top_of_an_existing_database(conn, monkeypatch):
    db.migrate(conn)
    conn.execute("INSERT INTO artifacts (hash, content, created_at) VALUES (?, ?, ?)",
                 ("a" * 64, b"kept", "2026-12-05T00:00:00+00:00"))  # fmt: skip
    version = _add_migration(monkeypatch, "CREATE TABLE added_later (x INTEGER) STRICT;")

    assert db.migrate(conn) == version

    assert _tables(conn) == OUR_TABLES | {"added_later"}
    assert db.schema_version(conn) == version
    assert conn.execute("SELECT content FROM artifacts").fetchone()[0] == b"kept"


def test_a_failed_migration_leaves_the_database_unchanged(conn, monkeypatch):
    _add_migration(monkeypatch, "CREATE TABLE half (x INTEGER); CREATE TABLE half (x INTEGER);")

    with pytest.raises(sqlite3.OperationalError, match="already exists"):
        db.migrate(conn)

    assert _tables(conn) == set()  # not even the first, correct script stays
    assert db.schema_version(conn) == 0
    assert not conn.in_transaction


def test_a_database_newer_than_the_code_is_refused(conn):
    db.migrate(conn)
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")

    with pytest.raises(db.SchemaVersionError, match="update the code"):
        db.migrate(conn)

    assert db.schema_version(conn) == db.SCHEMA_VERSION + 1


def test_write_transaction_commits_at_the_end_and_rolls_back_on_an_error(conn):
    conn.execute("CREATE TABLE notes (text TEXT)")

    with db.write_transaction(conn):
        conn.execute("INSERT INTO notes VALUES ('kept')")
    with pytest.raises(RuntimeError), db.write_transaction(conn):
        conn.execute("INSERT INTO notes VALUES ('dropped')")
        raise RuntimeError("something failed halfway")

    assert [row[0] for row in conn.execute("SELECT text FROM notes")] == ["kept"]
    assert not conn.in_transaction


def test_foreign_keys_are_enforced_on_our_connections(conn):
    db.migrate(conn)

    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute(
            "INSERT INTO artifact_llm_calls (artifact_hash, llm_call_id, created_at) "
            "VALUES (?, 'call-1', '2026-12-05T00:00:00+00:00')",
            ("f" * 64,),
        )


def test_a_version_1_database_gets_the_call_log_and_keeps_its_data(conn, monkeypatch):
    with monkeypatch.context() as patch:  # the code as it was released with version 1
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:1])
        patch.setattr(db, "SCHEMA_VERSION", 1)
        assert db.migrate(conn) == 1
    assert _tables(conn) == OUR_TABLES - {"llm_calls"}
    conn.execute("INSERT INTO artifacts (hash, content, created_at) VALUES (?, ?, ?)",
                 ("a" * 64, b"kept", "2026-12-05T00:00:00+00:00"))  # fmt: skip

    assert db.migrate(conn) == db.SCHEMA_VERSION

    assert _tables(conn) == OUR_TABLES
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert conn.execute("SELECT content FROM artifacts").fetchone()[0] == b"kept"
