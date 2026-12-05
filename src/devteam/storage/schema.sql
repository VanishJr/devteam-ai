-- DevTeam AI schema, version 1 (backlog item B-11).
--
-- Applied by devteam.storage.db.migrate inside one transaction. The schema version is kept
-- in PRAGMA user_version; migrate sets it after this script has run.
--
-- History is append-only (AGENTS.md rule 5). Every table below has three triggers:
--   *_no_update   rejects UPDATE
--   *_no_delete   rejects DELETE
--   *_no_replace  rejects an INSERT that collides with an existing row. Without it,
--                 INSERT OR REPLACE would delete the old row without firing the DELETE
--                 trigger.
-- The triggers stop mistakes in our own code. Someone who edits the file directly can drop
-- them. What still shows such an edit: the hash chain for `events`, and the content hash
-- for the content of an artifact. Nothing here shows a removed artifact or a changed row
-- of `artifact_llm_calls`; an event that names the artifact and its call in its payload
-- puts both under the hash chain.
--
-- The LLM call log (table llm_calls) arrives with backlog item B-15. Hidden-test results
-- are not stored here: they live in a separate database file that only devteam.scoring
-- writes.

-- One row per step of a run. One hash chain covers the whole database: `prev_hash` is the
-- `hash` of the row with the previous `seq`, and `hash` covers every other column.
CREATE TABLE events (
    seq               INTEGER PRIMARY KEY,   -- 1, 2, 3, ... with no gaps
    event_type        TEXT NOT NULL CHECK (event_type <> ''),
    project_id        TEXT,
    task_id           TEXT,
    attempt_id        TEXT,
    parent_attempt_id TEXT,                  -- set when the attempt is a retry
    run_id            TEXT,
    retry_from_seq    INTEGER REFERENCES events (seq)   -- the event a retry started from
                      CHECK (retry_from_seq < seq),
    payload           TEXT NOT NULL CHECK (json_valid(payload)),
    created_at        TEXT NOT NULL,         -- UTC, ISO 8601
    prev_hash         TEXT NOT NULL UNIQUE CHECK (length(prev_hash) = 64),
    hash              TEXT NOT NULL UNIQUE CHECK (length(hash) = 64)
) STRICT;

CREATE INDEX events_by_run ON events (run_id, seq);

CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events is append-only: UPDATE is not allowed');
END;

CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events is append-only: DELETE is not allowed');
END;

CREATE TRIGGER events_no_replace BEFORE INSERT ON events
WHEN EXISTS (
    SELECT 1 FROM events
    WHERE seq = NEW.seq OR hash = NEW.hash OR prev_hash = NEW.prev_hash
)
BEGIN
    SELECT RAISE(ABORT, 'events is append-only: an existing row cannot be replaced');
END;

-- Content-addressed store: `hash` is the SHA-256 of `content`, so identical content is
-- stored once. The *_no_replace triggers of this table and the next also compare `rowid`,
-- the hidden row number SQLite adds: a replace can be aimed at it as well.
CREATE TABLE artifacts (
    hash       TEXT NOT NULL PRIMARY KEY CHECK (length(hash) = 64),
    content    BLOB NOT NULL,
    created_at TEXT NOT NULL                 -- when this content was first stored
) STRICT;

CREATE TRIGGER artifacts_no_update BEFORE UPDATE ON artifacts
BEGIN
    SELECT RAISE(ABORT, 'artifacts is append-only: UPDATE is not allowed');
END;

CREATE TRIGGER artifacts_no_delete BEFORE DELETE ON artifacts
BEGIN
    SELECT RAISE(ABORT, 'artifacts is append-only: DELETE is not allowed');
END;

CREATE TRIGGER artifacts_no_replace BEFORE INSERT ON artifacts
WHEN EXISTS (SELECT 1 FROM artifacts WHERE hash = NEW.hash OR rowid = NEW.rowid)
BEGIN
    SELECT RAISE(ABORT, 'artifacts is append-only: an existing row cannot be replaced');
END;

-- Which LLM call produced which artifact. This is its own table because two calls can
-- produce the same content: the artifact is stored once and keeps a link to each call.
-- `llm_call_id` will point to the call log of backlog item B-15.
CREATE TABLE artifact_llm_calls (
    artifact_hash TEXT NOT NULL REFERENCES artifacts (hash),
    llm_call_id   TEXT NOT NULL CHECK (llm_call_id <> ''),
    created_at    TEXT NOT NULL,
    PRIMARY KEY (artifact_hash, llm_call_id)
) STRICT;

CREATE TRIGGER artifact_llm_calls_no_update BEFORE UPDATE ON artifact_llm_calls
BEGIN
    SELECT RAISE(ABORT, 'artifact_llm_calls is append-only: UPDATE is not allowed');
END;

CREATE TRIGGER artifact_llm_calls_no_delete BEFORE DELETE ON artifact_llm_calls
BEGIN
    SELECT RAISE(ABORT, 'artifact_llm_calls is append-only: DELETE is not allowed');
END;

CREATE TRIGGER artifact_llm_calls_no_replace BEFORE INSERT ON artifact_llm_calls
WHEN EXISTS (
    SELECT 1 FROM artifact_llm_calls
    WHERE (artifact_hash = NEW.artifact_hash AND llm_call_id = NEW.llm_call_id)
       OR rowid = NEW.rowid
)
BEGIN
    SELECT RAISE(ABORT, 'artifact_llm_calls is append-only: an existing row cannot be replaced');
END;
