"""Connection handling and schema migration.

`connect` opens a SQLite database file and `migrate` brings its schema to the version this
code expects. The schema version is the integer SQLite keeps in the file header
(`PRAGMA user_version`): 0 for a new file, 1 after `schema.sql` has been applied.

A migration is one SQL script. The script and the new version number are written in one
transaction, so a failed migration leaves the database exactly as it was.

The database path is a parameter. Nothing here reads settings or the environment.

Requirements (docs/requirements.md): F9, N3.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

# (schema version, SQL script in this package), oldest first. A schema change is a new
# entry with a new script. A script that has been released is never edited.
MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, "schema.sql"),
    (2, "migration_2_llm_calls.sql"),
    (3, "migration_3_call_start.sql"),
)
SCHEMA_VERSION = MIGRATIONS[-1][0]


class SchemaVersionError(RuntimeError):
    """The database was written by a newer version of this code."""


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database at `path`. Call `migrate` before using a new file.

    The folder of `path` must exist; creating it is the caller's job. The connection does
    not open transactions on its own: every write in this package goes through
    `write_transaction`. Use one connection per thread.
    """
    conn = sqlite3.connect(path, autocommit=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")  # wait up to 5 s for another writer
    return conn


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Run the block as one write transaction: commit at the end, roll back on an error.

    `BEGIN IMMEDIATE` takes the write lock at the start, so nobody else can write between
    the reads and the writes of the block.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:  # a failed COMMIT must not leave the write lock held
            conn.execute("ROLLBACK")
        raise


def schema_version(conn: sqlite3.Connection) -> int:
    """Return the schema version stored in the database (0 for a new file)."""
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    """Apply every migration the database does not have yet and return its version.

    Running it again on an up-to-date database changes nothing and takes no write lock.
    """
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"the database has schema version {current}, but this code knows only "
            f"version {SCHEMA_VERSION}; update the code"
        )
    if current == SCHEMA_VERSION:
        return current
    with write_transaction(conn):
        current = schema_version(conn)  # again: another process may have migrated meanwhile
        for version, script_name in MIGRATIONS:
            if version > current:
                conn.executescript(_read_script(script_name))
                conn.execute(f"PRAGMA user_version = {version:d}")
    return SCHEMA_VERSION


def _read_script(script_name: str) -> str:
    """Return the text of a migration script that ships inside this package."""
    return resources.files(__package__).joinpath(script_name).read_text("utf-8")


def utc_now() -> str:
    """Return the current UTC time as ISO 8601 text, the format of every `created_at`."""
    return datetime.now(UTC).isoformat(timespec="microseconds")
