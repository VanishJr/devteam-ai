"""The scores database: how saved revisions did on the hidden tests, as numbers and outcomes.

It is its own SQLite file, `<state folder>/scores.db`, apart from the run-time database of
events, artifacts and calls. Only `devteam.scoring` writes or reads it (docs/protocol.md,
section 9), and run-time code may not import it (`uv run lint-imports`).

What it stores, and what it never stores. For each scored revision and each hidden suite:
whether the suite passed, the outcome of every test by its number (the position in the
list), whether the code loaded, how the execution ended and, for MBPP+, whether the final
line was seen. Never test text, assertion messages or output: `SuiteResult` of the harness
has no field for them, and this file stores only its fields.

Each pass also stores its conditions, what it scored and how: the head of the event log,
the sandbox image and limits, the hashes of the sweep's two files, and one SHA-256 over the
hidden records it used. That hash is the only value here that is computed from the text of
the hidden records. It shows that the records changed between two passes and nothing else:
the split gives every record a long random marker, so no record can be found by trying
texts against the hash.

Passes. Every `devteam score` is a new pass with its own number. A pass is complete only
once it has a row in `finished_passes`. A pass that stops part way (a Docker failure,
another sandbox image, an error of this database, Ctrl-C) keeps the rows it wrote, but
without that row it does not count. The protocol scores a sweep twice and compares the
passes (section 10); `compare` lists every difference.

History is append-only, as in the run-time database: every table rejects UPDATE, DELETE
and an INSERT that would replace a row, and a finished pass takes no further row.

Requirements (docs/requirements.md): F8, N4, N7.
"""

import dataclasses
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from devteam.config import Settings
from devteam.domain.models import EndReason, TestOutcome
from devteam.sandbox.base import SandboxLimits
from devteam.scoring.harness import HiddenTestResult, SuiteName, SuiteResult
from devteam.storage.db import connect, utc_now, write_transaction

SCORES_DATABASE = "scores.db"
SCHEMA_VERSION = 1
Scope = Literal["sweep", "run"]

SCHEMA = (
    """
CREATE TABLE passes (
    pass_id           INTEGER PRIMARY KEY,   -- 1, 2, 3, ...
    scope             TEXT NOT NULL CHECK (scope IN ('sweep', 'run')),
    target_id         TEXT NOT NULL CHECK (target_id <> ''),   -- the sweep id or the run id
    head_seq          INTEGER NOT NULL CHECK (head_seq >= 1),  -- the event log it scored
    head_hash         TEXT NOT NULL CHECK (length(head_hash) = 64),
    image             TEXT NOT NULL CHECK (image <> ''),       -- sandbox image tag and ID
    -- The limits of one execution (`scoring_limits`): the time limit of scoring, and the
    -- other limits of the sandbox under the names of their settings.
    scoring_timeout_s  REAL NOT NULL CHECK (scoring_timeout_s > 0),
    sandbox_memory_mb  INTEGER NOT NULL CHECK (sandbox_memory_mb > 0),
    sandbox_cpus       REAL NOT NULL CHECK (sandbox_cpus > 0),
    sandbox_pids       INTEGER NOT NULL CHECK (sandbox_pids > 0),
    sandbox_scratch_mb INTEGER NOT NULL CHECK (sandbox_scratch_mb > 0),
    sandbox_output_mb  INTEGER NOT NULL CHECK (sandbox_output_mb > 0),
    -- The files that made the sweep closed, as they were scored. NULL for a run outside a
    -- sweep. A later change of which run counts shows as a different hash.
    manifest_sha256   TEXT CHECK (manifest_sha256 IS NULL OR length(manifest_sha256) = 64),
    closure_sha256    TEXT CHECK (closure_sha256 IS NULL OR length(closure_sha256) = 64),
    -- One SHA-256 over the hidden records of the scored tasks, as the pass loaded them. A
    -- new split (`devteam data split --force`) shows as a different hash.
    hidden_sha256     TEXT NOT NULL CHECK (length(hidden_sha256) = 64),
    started_at        TEXT NOT NULL,
    CHECK ((manifest_sha256 IS NULL) = (closure_sha256 IS NULL))
) STRICT;

CREATE TABLE suite_scores (
    pass_id         INTEGER NOT NULL REFERENCES passes (pass_id),
    run_id          TEXT NOT NULL CHECK (run_id <> ''),
    task_id         INTEGER NOT NULL CHECK (task_id >= 1),
    variant         TEXT NOT NULL CHECK (variant <> ''),
    repetition      INTEGER CHECK (repetition IS NULL OR repetition >= 1),  -- NULL outside a sweep
    revision        INTEGER NOT NULL CHECK (revision >= 1),
    code_hash       TEXT NOT NULL CHECK (length(code_hash) = 64),
    suite           TEXT NOT NULL CHECK (suite IN ('asserts', 'plus')),
    passed          INTEGER NOT NULL CHECK (passed IN (0, 1)),
    outcomes        TEXT NOT NULL CHECK (json_valid(outcomes)),  -- outcome codes by test number
    loaded          INTEGER NOT NULL CHECK (loaded IN (0, 1)),
    end_reason      TEXT NOT NULL CHECK (end_reason <> ''),
    final_line_seen INTEGER CHECK (final_line_seen IS NULL OR final_line_seen IN (0, 1)),
    PRIMARY KEY (pass_id, run_id, revision, suite)
) STRICT;

CREATE TABLE finished_passes (
    pass_id           INTEGER PRIMARY KEY REFERENCES passes (pass_id),
    scored_revisions  INTEGER NOT NULL CHECK (scored_revisions >= 0),
    finished_at       TEXT NOT NULL
) STRICT;
"""
    + "".join(
        f"""
CREATE TRIGGER {table}_no_update BEFORE UPDATE ON {table}
BEGIN
    SELECT RAISE(ABORT, '{table} is append-only: UPDATE is not allowed');
END;

CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table}
BEGIN
    SELECT RAISE(ABORT, '{table} is append-only: DELETE is not allowed');
END;

CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table}
WHEN EXISTS (SELECT 1 FROM {table} WHERE {key} OR rowid = NEW.rowid)
BEGIN
    SELECT RAISE(ABORT, '{table} is append-only: an existing row cannot be replaced');
END;
"""
        for table, key in (
            ("passes", "pass_id = NEW.pass_id"),
            (
                "suite_scores",
                "pass_id = NEW.pass_id AND run_id = NEW.run_id AND revision = NEW.revision "
                "AND suite = NEW.suite",
            ),
            ("finished_passes", "pass_id = NEW.pass_id"),
        )
    )
    + """
CREATE TRIGGER suite_scores_of_a_finished_pass BEFORE INSERT ON suite_scores
WHEN EXISTS (SELECT 1 FROM finished_passes WHERE pass_id = NEW.pass_id)
BEGIN
    SELECT RAISE(ABORT, 'suite_scores: the pass is finished, no row can be added to it');
END;
"""
)


class ScoresDatabaseError(RuntimeError):
    """The scores database was written by a newer version of this code."""


class RevisionKey(BaseModel):
    """Which revision a score is about."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(min_length=1)
    task_id: int = Field(ge=1)
    variant: str = Field(min_length=1)
    repetition: int | None = Field(default=None, ge=1)  # None for a run outside a sweep
    revision: int = Field(ge=1)
    code_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class SuiteScore(BaseModel):
    """One stored row: one hidden suite of one revision. Numbers and outcomes only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision: RevisionKey
    suite: SuiteName
    passed: bool
    outcomes: list[TestOutcome]  # by test number: the first is test 1
    loaded: bool
    end_reason: EndReason
    final_line_seen: bool | None


def scores_path(settings: Settings) -> Path:
    """Return the scores database file in the state folder of the settings."""
    return settings.state_dir / SCORES_DATABASE


def open_scores(path: Path) -> sqlite3.Connection:
    """Open the scores database at `path`, creating its tables in a new file.

    The folder of `path` must exist. Raises `ScoresDatabaseError` for a newer schema.
    """
    conn = connect(path)
    try:
        if _version(conn) < SCHEMA_VERSION:
            with write_transaction(conn):
                # Read again under the write lock: another process may have made the tables.
                if _version(conn) < SCHEMA_VERSION:
                    conn.executescript(SCHEMA)
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION:d}")
        version = _version(conn)
        if version > SCHEMA_VERSION:
            raise ScoresDatabaseError(
                f"{path} has schema version {version}, but this code knows only version "
                f"{SCHEMA_VERSION}; update the code"
            )
    except BaseException:
        conn.close()
        raise
    return conn


def _version(conn: sqlite3.Connection) -> int:
    """Return the schema version stored in the file header (0 for a new file)."""
    return conn.execute("PRAGMA user_version").fetchone()[0]


class PassConditions(BaseModel):
    """What a pass scored and how: the same for two passes that measure the same thing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: Scope
    target_id: str = Field(min_length=1)
    head_seq: int = Field(ge=1)
    head_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    image: str = Field(min_length=1)
    scoring_timeout_s: float = Field(gt=0)
    sandbox_memory_mb: int = Field(gt=0)
    sandbox_cpus: float = Field(gt=0)
    sandbox_pids: int = Field(gt=0)
    sandbox_scratch_mb: int = Field(gt=0)
    sandbox_output_mb: int = Field(gt=0)
    manifest_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    closure_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    hidden_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def limit_conditions(limits: SandboxLimits) -> dict[str, float]:
    """Return every limit of one execution under its name in `PassConditions`.

    The time limit is `scoring_timeout_s`; every other limit has the name of its setting,
    `sandbox_<limit>`. A limit added to `SandboxLimits` without a field in `PassConditions`
    makes every pass fail, so no limit can go unrecorded.
    """
    limit_values = dataclasses.asdict(limits)
    timeout_s = limit_values.pop("timeout_s")
    return {"scoring_timeout_s": timeout_s} | {
        f"sandbox_{name}": value for name, value in limit_values.items()
    }


def start_pass(conn: sqlite3.Connection, conditions: PassConditions) -> int:
    """Record the start of a pass and return its number."""
    with write_transaction(conn):
        row = conn.execute("SELECT coalesce(max(pass_id), 0) + 1 FROM passes").fetchone()
        pass_id = row[0]
        columns = conditions.model_dump()
        names = ", ".join(columns)
        conn.execute(
            f"INSERT INTO passes (pass_id, {names}, started_at) "
            f"VALUES (?, {', '.join('?' for _ in columns)}, ?)",
            (pass_id, *columns.values(), utc_now()),
        )
    return pass_id


def read_conditions(conn: sqlite3.Connection, pass_id: int) -> PassConditions:
    """Return what a pass scored and how."""
    row = conn.execute("SELECT * FROM passes WHERE pass_id = ?", (pass_id,)).fetchone()
    return PassConditions(**{name: row[name] for name in PassConditions.model_fields})


def add_result(
    conn: sqlite3.Connection, pass_id: int, revision: RevisionKey, result: HiddenTestResult
) -> None:
    """Store both suites of one revision, in one transaction."""
    with write_transaction(conn):
        for suite in (result.asserts, result.plus):
            score = _score_of(revision, suite)
            conn.execute(
                "INSERT INTO suite_scores (pass_id, run_id, task_id, variant, repetition, "
                "revision, code_hash, suite, passed, outcomes, loaded, end_reason, "
                "final_line_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pass_id,
                    revision.run_id,
                    revision.task_id,
                    revision.variant,
                    revision.repetition,
                    revision.revision,
                    revision.code_hash,
                    score.suite,
                    int(score.passed),
                    json.dumps(score.outcomes),
                    int(score.loaded),
                    score.end_reason,
                    None if score.final_line_seen is None else int(score.final_line_seen),
                ),
            )


def finish_pass(conn: sqlite3.Connection, pass_id: int, scored_revisions: int) -> None:
    """Mark a pass complete: only now does it count."""
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO finished_passes (pass_id, scored_revisions, finished_at) VALUES (?, ?, ?)",
            (pass_id, scored_revisions, utc_now()),
        )


def finished_passes(conn: sqlite3.Connection, scope: Scope, target_id: str) -> list[int]:
    """Return the numbers of the complete passes of a sweep or a run, oldest first."""
    rows = conn.execute(
        "SELECT p.pass_id FROM passes p JOIN finished_passes f ON f.pass_id = p.pass_id "
        "WHERE p.scope = ? AND p.target_id = ? ORDER BY p.pass_id",
        (scope, target_id),
    )
    return [row[0] for row in rows]


def read_pass(conn: sqlite3.Connection, pass_id: int) -> list[SuiteScore]:
    """Return the rows of a pass, by run, revision and suite."""
    rows = conn.execute(
        "SELECT * FROM suite_scores WHERE pass_id = ? ORDER BY run_id, revision, suite",
        (pass_id,),
    )
    return [_from_row(row) for row in rows]


def compare_passes(conn: sqlite3.Connection, earlier: int, later: int) -> list[str]:
    """Describe every difference between two passes, conditions first; empty if they agree.

    The head of the event log is compared only for a sweep: outside a sweep it is the head
    when the pass started, which moves on with every new run.
    """
    before, after = read_conditions(conn, earlier), read_conditions(conn, later)
    skip = set() if before.scope == "sweep" else {"head_seq", "head_hash"}
    differences = [
        f"pass condition {name}: {getattr(before, name)} -> {getattr(after, name)}"
        for name in PassConditions.model_fields
        if name not in skip and getattr(before, name) != getattr(after, name)
    ]
    return differences + compare(read_pass(conn, earlier), read_pass(conn, later))


def compare(earlier: Sequence[SuiteScore], later: Sequence[SuiteScore]) -> list[str]:
    """Describe every difference between the rows of two passes; empty if they agree."""
    first = {_key(score): score for score in earlier}
    second = {_key(score): score for score in later}
    differences = []
    for key in sorted(first.keys() | second.keys(), key=str):
        where = f"run {key[0]}, revision {key[1]}, {key[2]}"
        if key not in second:
            differences.append(f"{where}: only in the earlier pass")
        elif key not in first:
            differences.append(f"{where}: only in the later pass")
        else:
            # The revision's own fields (task, variant, code hash, ...) first, then the result.
            before = first[key].revision.model_dump() | first[key].model_dump(exclude={"revision"})
            after = second[key].revision.model_dump() | second[key].model_dump(exclude={"revision"})
            changed = [name for name in before if before[name] != after[name]]
            if changed:
                details = "; ".join(f"{name}: {before[name]} -> {after[name]}" for name in changed)
                differences.append(f"{where}: {details}")
    return differences


def _score_of(revision: RevisionKey, suite: SuiteResult) -> SuiteScore:
    """Keep the fields of a suite result that the database stores."""
    return SuiteScore(
        revision=revision,
        suite=suite.suite,
        passed=suite.passed,
        outcomes=suite.outcomes,
        loaded=suite.loaded,
        end_reason=suite.end_reason,
        final_line_seen=suite.final_line_seen,
    )


def _from_row(row: sqlite3.Row) -> SuiteScore:
    """Build a `SuiteScore` from a stored row."""
    revision = RevisionKey(
        run_id=row["run_id"],
        task_id=row["task_id"],
        variant=row["variant"],
        repetition=row["repetition"],
        revision=row["revision"],
        code_hash=row["code_hash"],
    )
    seen = row["final_line_seen"]
    return SuiteScore(
        revision=revision,
        suite=row["suite"],
        passed=bool(row["passed"]),
        outcomes=json.loads(row["outcomes"]),
        loaded=bool(row["loaded"]),
        end_reason=row["end_reason"],
        final_line_seen=None if seen is None else bool(seen),
    )


def _key(score: SuiteScore) -> tuple[str, int, str]:
    """Return what identifies a row inside one pass: run, revision number and suite."""
    return (score.revision.run_id, score.revision.revision, score.suite)
