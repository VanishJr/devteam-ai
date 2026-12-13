-- DevTeam AI schema, version 2 (backlog item B-15): the LLM call log.
--
-- Applied by devteam.storage.db.migrate on top of version 1 (schema.sql), in one
-- transaction. Rows are written and read by devteam.llm.call_log; its docstring explains
-- how the gateway uses them.
--
-- One row per attempt of a model call: a response, or a provider error. The place of an
-- attempt is its run (sweep, task, variant, repetition), its step and its attempt number:
--   step     the calls of a run that got a response, numbered 1, 2, 3, ...
--   attempt  1, 2, 3, ... within one step, continued after a restart
-- A step has at most one response: the index llm_calls_one_response_per_step holds the
-- database to that.
--
-- `call_id` is the SHA-256 of the row (devteam.llm.call_log.call_id_of). Events and
-- `artifact_llm_calls.llm_call_id` refer to a call by this id. The database does not check
-- that reference: `artifact_llm_calls` would have to be rebuilt to get a foreign key, and a
-- released append-only table is not rebuilt.
--
-- Text that can come from a model (the parts of a request, the text of a response) is
-- stored as JSON, ASCII only, like the payload of an event. Model output can contain half
-- of a two-part character, which a TEXT column refuses; in JSON it is an escape sequence.
--
-- Append-only, with the same three triggers as the tables of schema.sql. `seq` is the
-- hidden `rowid` itself, so the *_no_replace trigger covers a replace aimed at it.

CREATE TABLE llm_calls (
    seq                 INTEGER PRIMARY KEY,   -- order of writing; not part of call_id
    call_id             TEXT NOT NULL UNIQUE CHECK (length(call_id) = 64),
    sweep_id            TEXT NOT NULL CHECK (sweep_id <> ''),
    task_id             TEXT NOT NULL CHECK (task_id <> ''),
    variant             TEXT NOT NULL CHECK (variant <> ''),
    repetition          INTEGER NOT NULL CHECK (repetition >= 1),
    step                INTEGER NOT NULL CHECK (step >= 1),
    attempt             INTEGER NOT NULL CHECK (attempt >= 1),
    role                TEXT NOT NULL,
    call_kind           TEXT NOT NULL,
    prompt_version      TEXT NOT NULL,
    parts               TEXT NOT NULL CHECK (json_valid(parts)),   -- tagged by origin
    output_schema       TEXT CHECK (output_schema IS NULL OR json_valid(output_schema)),
    max_output_tokens   INTEGER NOT NULL CHECK (max_output_tokens >= 1),
    parameters          TEXT NOT NULL CHECK (json_valid(parameters)),   -- of the adapter
    outcome             TEXT NOT NULL
                        CHECK (outcome IN ('response', 'transient_error', 'fatal_error')),
    response_text       TEXT CHECK (response_text IS NULL OR json_valid(response_text)),
    model_id            TEXT,                  -- as returned by the provider
    stop                TEXT CHECK (stop IN ('end', 'max_tokens', 'refusal')),
    input_tokens        INTEGER CHECK (input_tokens >= 0),
    output_tokens       INTEGER CHECK (output_tokens >= 0),
    cached_input_tokens INTEGER CHECK (cached_input_tokens >= 0),
    error               TEXT,                  -- error type and message of a failed attempt
    created_at          TEXT NOT NULL,         -- UTC, ISO 8601
    UNIQUE (sweep_id, task_id, variant, repetition, step, attempt),
    -- A response has its text, model id, stop reason and usage. A failed attempt has an
    -- error and no response. Its usage columns are empty today; they are not forbidden,
    -- so that the tokens of a failed call can be stored without a new table if a provider
    -- ever reports them.
    CHECK (
        CASE outcome
            WHEN 'response' THEN
                response_text IS NOT NULL AND model_id IS NOT NULL AND stop IS NOT NULL
                AND input_tokens IS NOT NULL AND output_tokens IS NOT NULL
                AND cached_input_tokens IS NOT NULL AND error IS NULL
            ELSE error IS NOT NULL AND response_text IS NULL AND stop IS NULL
        END
    )
) STRICT;

CREATE UNIQUE INDEX llm_calls_one_response_per_step
    ON llm_calls (sweep_id, task_id, variant, repetition, step)
    WHERE outcome = 'response';

CREATE TRIGGER llm_calls_no_update BEFORE UPDATE ON llm_calls
BEGIN
    SELECT RAISE(ABORT, 'llm_calls is append-only: UPDATE is not allowed');
END;

CREATE TRIGGER llm_calls_no_delete BEFORE DELETE ON llm_calls
BEGIN
    SELECT RAISE(ABORT, 'llm_calls is append-only: DELETE is not allowed');
END;

-- Covers every uniqueness rule of the table: seq (the rowid), call_id, the place of an
-- attempt, and one response per step.
CREATE TRIGGER llm_calls_no_replace BEFORE INSERT ON llm_calls
WHEN EXISTS (
    SELECT 1 FROM llm_calls
    WHERE seq = NEW.seq
       OR call_id = NEW.call_id
       OR (sweep_id = NEW.sweep_id AND task_id = NEW.task_id AND variant = NEW.variant
           AND repetition = NEW.repetition AND step = NEW.step
           AND (attempt = NEW.attempt OR (outcome = 'response' AND NEW.outcome = 'response')))
)
BEGIN
    SELECT RAISE(ABORT, 'llm_calls is append-only: an existing row cannot be replaced');
END;
