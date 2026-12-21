-- DevTeam AI schema, version 3 (backlog item B-18): a start number in the key of a run.
--
-- Applied by devteam.storage.db.migrate on top of version 2, in one transaction.
--
-- Why. A voided run (docs/protocol.md, section 10) is started again fresh. With the key
-- of version 2 (sweep, task, variant, repetition) the second start would find the answers
-- of the voided run and continue it. So the key gets a fifth part, `start`: the number of
-- the start, stored from the second start on. The sweep id stays the official one in
-- every row, so whoever reads a sweep by its id (leak audit, model check, comparison with
-- the provider's usage report) sees every start.
--
-- `start` is empty (NULL) for the first start of a manifest entry and for a run outside a
-- sweep, and 2 for the start that replaces a voided run. A first start therefore stores
-- exactly what it stored in version 2, and every row written before this version is a
-- row of a first start. devteam.llm.call_log puts `start` into `call_id` only when it is
-- set, so the id of every stored row is still the hash of its row. A query that compares
-- start numbers reads the column as coalesce(start, 1): NULL fits no comparison.
--
-- What does not change: the table itself. A released append-only table is not rebuilt,
-- and its rule UNIQUE (sweep_id, task_id, variant, repetition, step, attempt) is part of
-- the table. It has no `start`, so two starts of one entry cannot both have attempt 1 of
-- step 1. The attempt numbers of a step therefore go on from one start to the next, as
-- they go on after a restart: if the first start used attempts 1 and 2 of step 1, the
-- first attempt of step 1 in start 2 is attempt 3. The rule is kept by
-- devteam.llm.call_log; the place of an attempt stays unique across all starts.
--
-- What changes: "at most one response per step" now means per step of one start. The
-- index and the *_no_replace trigger that hold the database to it are made again with
-- `start`. NULL counts as a value of its own there (`coalesce`, `IS`), so a first start
-- is held to the rule exactly as before.

ALTER TABLE llm_calls ADD COLUMN start INTEGER CHECK (start >= 2);

DROP INDEX llm_calls_one_response_per_step;

CREATE UNIQUE INDEX llm_calls_one_response_per_step
    ON llm_calls (sweep_id, task_id, variant, repetition, coalesce(start, 1), step)
    WHERE outcome = 'response';

DROP TRIGGER llm_calls_no_replace;

-- Covers every uniqueness rule of the table: seq (the rowid), call_id, the place of an
-- attempt (in every start), and one response per step of one start.
CREATE TRIGGER llm_calls_no_replace BEFORE INSERT ON llm_calls
WHEN EXISTS (
    SELECT 1 FROM llm_calls
    WHERE seq = NEW.seq
       OR call_id = NEW.call_id
       OR (sweep_id = NEW.sweep_id AND task_id = NEW.task_id AND variant = NEW.variant
           AND repetition = NEW.repetition AND step = NEW.step
           AND (attempt = NEW.attempt
                OR (start IS NEW.start AND outcome = 'response' AND NEW.outcome = 'response')))
)
BEGIN
    SELECT RAISE(ABORT, 'llm_calls is append-only: an existing row cannot be replaced');
END;
