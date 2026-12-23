"""Run saved code revisions against the hidden tests in the sandbox (`devteam score`).

`devteam score --sweep SWEEP_ID` scores a closed sweep; `devteam score --run RUN_ID` scores
one finished benchmark run. A sweep is the runs of the entries of its manifest, whether
they count, were interrupted or were voided; a run that names the sweep for any other task,
variant or repetition is not scored. Both commands run every saved revision (every
`revision_created` event) against both hidden suites with the harness of B-07, one
execution at a time (docs/protocol.md, section 10), and store the results in the scores
database (`scoring.scores`), never in the run-time database, which is opened read-only.

What is refused, before a pass starts:

- A sweep that is not closed. Closing (`devteam eval`, B-18) writes `closed.json`: the
  SHA-256 of the manifest, the head of the event log and the run that counts for each entry
  of the manifest (`evaluation.manifest`). The manifest must still have that hash, the event
  log must still hold that head, and no event of the sweep may come after it. Each counted
  run must be a run of this sweep for its own entry, named once, end with a final event
  before the head, and be the run of its entry with the highest start number (a voided run
  starts again with the next one, #91; a run without one is start 1). So all generation of
  a sweep is over before its scoring starts (protocol, section 9). A sweep that is closed
  while the command is reading the event log is refused too: score again.
- A run-time database that cannot be read, an event log that fails its hash check, and an
  event that does not fit its type or whose payload cannot be read. The log is read once
  and checked on the rows that were read (`EventLog.read_verified`).
- A run that has not finished, a product run (it has no hidden tests), a run of a sweep
  that is not closed, and a run that names a sweep but is for no entry of its manifest. A
  run outside a sweep must be about a dev task.
- A revision number that appears twice in one run, a revision whose code is missing from
  the artifact store, and a task without a valid hidden record.
- Docker that is not running or a sandbox image that is not built.
- A second `devteam score` while one is running (`scores.lock` in the state folder), a
  state folder in which that lock file cannot be made or written, and a scores database
  that SQLite cannot open or start a pass in.

Each command is a new pass of the scores database, which records what was scored: the
head, the image, every limit of the sandbox, the hashes of the sweep's two files, and one
hash over the hidden records it used. A pass counts only when it is complete. Docker
failing, the sandbox image changing, an error of the scores database or Ctrl-C stops it
with nothing counted, and the next command starts a new pass. A complete pass is compared
with the previous complete pass of the same sweep or run: conditions first, then every
result. Every difference is printed, and the exit code is 3 when there is one (protocol,
section 10: a sweep is scored twice and the two passes compared). If the scores database
fails after the pass is complete, or Ctrl-C comes then, the pass counts and the message
says so.

How far the image check goes. Docker is asked for the image of the sandbox tag before the
first execution and again after the last one, and another answer stops the pass. In
between, the scorer compares the image that the harness reports for each revision, which
is the image of the first of its two executions. The Docker sandbox asks Docker once, at
its first execution, and repeats that answer from then on, so after that execution only
the question at the end can show a tag that was built again. A tag that named another
image for a while and the first one again at the end is not noticed: the containers start
by tag, not by image ID.

Nothing flows back to the agents: no run-time module may import this module
(`uv run lint-imports`), and the output names runs, revisions and suites, never tests. The
scoring process loads no engine, agent or provider SDK.

Requirements (docs/requirements.md): F8, N4, N7, E1.
"""

import dataclasses
import hashlib
import os
import sqlite3
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from devteam.benchmark.public import load_task_ids
from devteam.config import Settings
from devteam.domain.events import RevisionCreated, RunEvent, TaskSubmitted, read_event
from devteam.evaluation.manifest import (
    EntryKey,
    SweepClosure,
    SweepFileError,
    SweepManifest,
    entry_key,
    read_closure,
    read_manifest,
)
from devteam.orchestrator.state_machine import Mode, is_final
from devteam.sandbox.base import Sandbox, SandboxLimits
from devteam.sandbox.docker_runner import DockerSandbox, SandboxUnavailable
from devteam.scoring.harness import run_suites, scoring_limits
from devteam.scoring.hidden_store import HiddenDataError, HiddenRecord, load_hidden_record
from devteam.scoring.scores import (
    PassConditions,
    RevisionKey,
    Scope,
    ScoresDatabaseError,
    add_result,
    compare_passes,
    finish_pass,
    finished_passes,
    limit_conditions,
    open_scores,
    scores_path,
    start_pass,
)
from devteam.storage.artifacts import ArtifactCorruptedError, ArtifactStore
from devteam.storage.db import SCHEMA_VERSION, connect, schema_version
from devteam.storage.event_log import Event, EventLog, canonical_json
from devteam.storage.queries import INTERRUPTED, STATE_AFTER_EVENT

# The run-time database in the state folder. `orchestrator.launch.database_path` names the
# same file; it is not imported, because it loads the engine and the provider SDK. A unit
# test keeps the two equal.
RUN_TIME_DATABASE = "devteam.db"
MAX_TASK_ID_DIGITS = 9  # a benchmark task ID is a small number; longer text is not one
LOCK_FILE = "scores.lock"
MAX_PROCESS_ID_DIGITS = 10  # of the process ID in the lock file: a 32-bit number at most
PROGRESS_EVERY = 10  # print a progress line after this many scored revisions
# The pass is complete and counts, but differs from the one before. Not 2: that is what
# argparse returns for a command line it cannot read, such as `devteam score` with no option.
EXIT_DIFFERS = 3
EXIT_STOPPED_BY_USER = 130
NO_IMAGE_YET = "(asked of Docker once the inputs are checked)"


class ScoringRefusedError(Exception):
    """The sweep or run cannot be scored. The message says why; no pass was started."""


class ScoringStoppedError(Exception):
    """A pass stopped part way. Its rows stay, but the pass is not complete and never counts."""


@dataclass(frozen=True)
class Target:
    """What one pass scores: its conditions, and every revision with its code.

    `limits` are the limits of every execution of the pass and `records` the hidden records
    of its tasks, by task ID: the ones that `conditions` names. `other_runs` counts the runs
    that name the sweep but are for no entry of its manifest; they are not scored.
    """

    conditions: PassConditions
    revisions: list[tuple[RevisionKey, str]]
    limits: SandboxLimits
    records: Mapping[int, HiddenRecord]
    other_runs: int = 0


@dataclass(frozen=True)
class SweepRun:
    """A run of a sweep as the event log shows it up to the recorded head."""

    key: tuple[int, str, int]  # task id, variant, repetition
    start: int  # the start number of #91; 1 for a run without one
    final: bool


def score_command(
    *,
    sweep: str | None = None,
    run: str | None = None,
    sandbox: Sandbox | None = None,
    image_check: Callable[[], str] | None = None,
) -> int:
    """Run `devteam score` and return its exit code.

    Exactly one of `sweep` (a sweep id) and `run` (a run id). `sandbox` and `image_check`
    exist for tests. The command uses Docker, and `image_check` asks Docker for the image of
    the sandbox tag, before the first execution and after the last.

    Exit codes: 0 when the pass is complete, 3 when it is complete but differs from the
    previous one, 1 when scoring was refused or stopped, 130 when stopped by Ctrl-C. Also
    1, with a message that says so, when the pass is complete but the scores database
    failed before it could be compared. The command never returns 2 itself: that is
    argparse's code for a wrong command line.
    """
    if (sweep is None) == (run is None):
        return _refuse("give either --sweep or --run")
    try:
        settings = Settings()
    except (ValueError, OSError) as error:  # an invalid value, or a .env that cannot be read
        return _refuse(f"could not read the settings: {error}")
    try:
        found = _what_to_score(settings, sweep, run)
        if sandbox is None:
            sandbox, image_check = DockerSandbox(), _docker_image
        if image_check is None:
            raise ScoringRefusedError("a sandbox other than Docker needs an image check")
        image = image_check()  # Docker running and the image built, or refused here
        conditions = found.conditions.model_copy(update={"image": image})
        target = dataclasses.replace(found, conditions=conditions)
    except (ScoringRefusedError, SweepFileError, HiddenDataError, SandboxUnavailable) as error:
        return _refuse(str(error))
    except sqlite3.DatabaseError as error:  # no pass has started: only this database is open
        database = settings.state_dir / RUN_TIME_DATABASE
        return _refuse(f"{database} cannot be read as the run-time database: {error}")
    try:
        with _lock(settings.state_dir):
            return _score(settings, target, sandbox, image_check)
    except (ScoringRefusedError, ScoresDatabaseError) as error:
        return _refuse(str(error))
    except ScoringStoppedError as error:
        return _refuse(f"{error}. The pass is not complete and does not count; score again")
    except KeyboardInterrupt:
        print(
            "devteam score: stopped. The pass is not complete and does not count; score again",
            file=sys.stderr,
        )
        return EXIT_STOPPED_BY_USER


def _docker_image() -> str:
    """Ask Docker now for the image that the sandbox tag names (a new sandbox: no cache)."""
    return DockerSandbox().image_ref()


def _what_to_score(settings: Settings, sweep: str | None, run: str | None) -> Target:
    """Check the sweep or run and return the conditions and revisions of its pass.

    The image is not known yet: the caller asks Docker once every input has been checked.
    The code of every revision and the hidden record of every task are read here, so a
    missing or damaged one refuses the whole command before a pass starts.
    """
    if sweep is not None:
        # A malformed id or no manifest: refused first.
        manifest_file = read_manifest(settings.state_dir, sweep)
    database = settings.state_dir / RUN_TIME_DATABASE
    if not database.exists():
        raise ScoringRefusedError(f"there is no run yet: {database} does not exist")
    scope: Scope
    other_runs = 0
    with closing(_read_only(database)) as conn:
        head, events = _checked_events(EventLog(conn))
        if sweep is not None:
            scope, target = "sweep", sweep
            closed = _check_closed(settings, events, manifest_file)
            run_ids, other_runs = _manifest_runs(events, manifest_file[0])
        else:
            scope, target = "run", str(run)
            start = _finished_benchmark_run(events, target)
            if start.sweep_id is not None:
                manifest_file = read_manifest(settings.state_dir, start.sweep_id)
                closed = _check_closed(settings, events, manifest_file)
                if target not in _manifest_runs(events, manifest_file[0])[0]:
                    raise ScoringRefusedError(
                        f"run {target} names sweep {start.sweep_id}, but it is for no entry "
                        "of its manifest: of a sweep only the runs of its manifest are scored"
                    )
            else:
                _check_dev_task(start)
                closed = (head, None, None)
            run_ids = [target]
        revisions = _with_code(ArtifactStore(conn), _revisions(events, run_ids))
    head, manifest_hash, closure_hash = closed
    records = _hidden_records(revisions)
    limits = scoring_limits(settings)
    conditions = PassConditions(
        scope=scope,
        target_id=target,
        head_seq=head[0],
        head_hash=head[1],
        image=NO_IMAGE_YET,
        manifest_sha256=manifest_hash,
        closure_sha256=closure_hash,
        hidden_sha256=_records_sha256(records),
        **limit_conditions(limits),
    )
    return Target(conditions, revisions, limits, records, other_runs)


def _read_only(database: Path) -> sqlite3.Connection:
    """Open the run-time database so that nothing can be written to it."""
    conn = connect(database)
    conn.execute("PRAGMA query_only = ON")
    version = schema_version(conn)
    if version != SCHEMA_VERSION:
        conn.close()
        raise ScoringRefusedError(
            f"{database} has schema version {version}, but the scorer reads version "
            f"{SCHEMA_VERSION}"
        )
    return conn


def _check_closed(
    settings: Settings,
    events: Sequence[Event],
    manifest_file: tuple[SweepManifest, str],
) -> tuple[tuple[int, str], str, str]:
    """Refuse a sweep that is not closed; return its head and the hashes of its two files.

    `manifest_file` is the manifest as `read_manifest` returned it. Each of the two files is
    read once, and every check and both recorded hashes are about those bytes. `events` are
    the checked events of the log (`_checked_events`): the recorded head is looked up in
    them, not in the database again, so every check here is about the one reading.
    """
    manifest, manifest_hash = manifest_file
    sweep_id = manifest.sweep_id
    closure_file = read_closure(settings.state_dir, sweep_id)
    if closure_file is None:
        raise ScoringRefusedError(
            f"sweep {sweep_id} is not closed. Only a closed sweep can be scored: the sweep "
            "runner closes a sweep when every entry of its manifest has a run that counts"
        )
    closure, closure_hash = closure_file
    if closure.manifest_sha256 != manifest_hash:
        raise ScoringRefusedError(f"the manifest of sweep {sweep_id} changed after it was closed")
    if not closure.matches(manifest):
        raise ScoringRefusedError(
            f"the closing record of sweep {sweep_id} does not fit its manifest"
        )
    head = (closure.head_seq, closure.head_hash)
    # The checked events are numbered 1, 2, 3, ...: event `seq` is at index `seq - 1`.
    if head[0] > len(events) or events[head[0] - 1].hash != head[1]:
        raise ScoringRefusedError(
            f"the event log does not hold the head recorded when sweep {sweep_id} was closed: "
            "its end was removed or rewritten. If the sweep was closed while this command "
            "was reading the log, score again"
        )
    runs = _sweep_runs(events, sweep_id, head[0])
    # An event of the sweep names it as its project. An event that only carries the ID of
    # one of its runs is one too: the recorded head must cover everything that is scored.
    later = [
        event.seq
        for event in events
        if event.seq > head[0] and (event.project_id == sweep_id or event.run_id in runs)
    ]
    if later:
        raise ScoringRefusedError(
            f"sweep {sweep_id} has events after it was closed, from event {later[0]} on"
        )
    _check_counted_runs(closure, runs)
    return head, manifest_hash, closure_hash


def _sweep_runs(events: Sequence[Event], sweep_id: str, head_seq: int) -> dict[str, SweepRun]:
    """Return the runs of a sweep in the event log up to the recorded head, by run id."""
    starts: dict[str, TaskSubmitted] = {}
    last: dict[str, str] = {}
    for event in events:
        if event.seq > head_seq:
            break
        if event.event_type == TaskSubmitted.event_type:
            start = _read(event)
            if isinstance(start, TaskSubmitted) and start.sweep_id == sweep_id:
                starts[start.ids.run_id] = start
        if event.run_id in starts:
            last[event.run_id] = event.event_type
    return {
        run_id: SweepRun(
            key=_entry_of(start),
            start=start.start or 1,  # a first start stores no start number
            final=_is_final(last[run_id]),
        )
        for run_id, start in starts.items()
    }


def _task_number(start: TaskSubmitted) -> int:
    """Return the benchmark task of a run as a number; refuse a run about anything else."""
    task_id = start.ids.task_id
    if not (task_id.isascii() and task_id.isdigit() and len(task_id) <= MAX_TASK_ID_DIGITS):
        raise ScoringRefusedError(f"run {start.ids.run_id} is not about a benchmark task")
    return int(task_id)


def _entry_of(start: TaskSubmitted) -> EntryKey:
    """Return the key of the manifest entry a run of a sweep is for: task, variant, repetition."""
    return (_task_number(start), start.variant, start.repetition or 1)


def _manifest_runs(events: Sequence[Event], manifest: SweepManifest) -> tuple[list[str], int]:
    """Return the runs of a sweep that are for an entry of its manifest, oldest first.

    Only the runs of the manifest are official (protocol, section 10). Every run of an
    entry is returned, whether it counts, was interrupted or was voided. The second value
    is the number of runs that name the sweep but are for no entry: they are never scored,
    so a run of a task outside the manifest cannot get a score by naming a closed sweep.
    """
    entries = {entry_key(entry) for entry in manifest.entries}
    run_ids, other_runs = [], 0
    for start in _starts(events):
        if start.sweep_id != manifest.sweep_id:
            continue
        if _entry_of(start) in entries:
            run_ids.append(start.ids.run_id)
        else:
            other_runs += 1
    return run_ids, other_runs


def _check_counted_runs(closure: SweepClosure, runs: dict[str, SweepRun]) -> None:
    """Refuse a closing record whose counted runs the event log does not bear out."""
    named = [counted.run_id for counted in closure.runs]
    twice = sorted({run_id for run_id in named if named.count(run_id) > 1})
    if twice:
        raise ScoringRefusedError(f"the closing record names run {twice[0]} for two entries")
    for counted in closure.runs:
        entry = (counted.task_id, counted.variant, counted.repetition)
        where = f"the closing record counts run {counted.run_id} for {_entry_text(entry)}"
        run = runs.get(counted.run_id)
        if run is None:
            raise ScoringRefusedError(f"{where}, but the sweep has no such run")
        if run.key != entry:
            raise ScoringRefusedError(f"{where}, but that run is for {_entry_text(run.key)}")
        if not run.final:
            raise ScoringRefusedError(f"{where}, but it has no final event before the head")
        highest = max(other.start for other in runs.values() if other.key == entry)
        if run.start != highest:
            raise ScoringRefusedError(
                f"{where}, but it is start {run.start} and the entry has a start {highest}"
            )


def _entry_text(entry: tuple[int, str, int]) -> str:
    """Name an entry of a manifest in words."""
    task_id, variant, repetition = entry
    return f"task {task_id}, {variant}, repetition {repetition}"


def _checked_events(log: EventLog) -> tuple[tuple[int, str], list[Event]]:
    """Return the head of the event log and its events, read once and checked as read.

    The chain is checked on the same rows the events are built from
    (`EventLog.read_verified`), so nothing is scored that the check did not cover, whatever
    happens to the database afterwards. A changed event is refused by its number.
    """
    try:
        check, events = log.read_verified()
    # A payload that is not JSON as the engine writes it: no JSON, a number too long for
    # `int`, or nested too deep. Nothing of it is quoted.
    except (ValueError, RecursionError):
        raise ScoringRefusedError(
            "an event of the event log has a payload that cannot be read: the engine did "
            "not write it this way"
        ) from None
    if not check.ok:
        raise ScoringRefusedError(
            f"the event log fails its hash check at event {check.bad_seq}: {check.problem}"
        )
    return (check.events_checked, check.head_hash), events


def _read(event: Event) -> RunEvent:
    """Turn a stored event into its class; refuse a log with an event that does not fit.

    The hash check comes first, so such an event was written this way, by something other
    than the engine. The message gives the number of the event and quotes nothing of it.
    """
    try:
        return read_event(event)
    # pydantic's ValidationError is a ValueError; a payload that is no object is a TypeError.
    except (ValueError, TypeError):
        raise ScoringRefusedError(
            f"event {event.seq} of the event log does not fit its type: the engine did not "
            "write it this way"
        ) from None


def _check_dev_task(start: TaskSubmitted) -> None:
    """Refuse a run outside a sweep on a task that is not a dev task.

    Outside an official sweep only dev tasks are scored: a score of a held-out or extension
    task could steer the prompts (AGENTS.md rule 1).
    """
    try:
        dev = load_task_ids("dev")
    except (OSError, ValueError) as error:  # missing, not readable, not whole numbers
        raise ScoringRefusedError(
            f"cannot check the task against splits/dev.txt: {error}"
        ) from None
    if _task_number(start) not in dev:
        raise ScoringRefusedError(
            f"run {start.ids.run_id} is about task {start.ids.task_id}, which is not in "
            "splits/dev.txt: outside a sweep only dev tasks are scored"
        )


def _starts(events: Sequence[Event]) -> list[TaskSubmitted]:
    """Return the `task_submitted` event of every run, oldest first."""
    starts = []
    for event in events:
        if event.event_type == TaskSubmitted.event_type:
            start = _read(event)
            if isinstance(start, TaskSubmitted):
                starts.append(start)
    return starts


def _finished_benchmark_run(events: Sequence[Event], run_id: str) -> TaskSubmitted:
    """Return the start of a finished benchmark run; refuse any other run."""
    own = [event for event in events if event.run_id == run_id]
    if not own:
        raise ScoringRefusedError(f"there is no run {run_id!r} in the event log")
    start = _read(own[0])
    if not isinstance(start, TaskSubmitted):
        raise ScoringRefusedError(f"run {run_id} does not start with task_submitted")
    if start.mode != Mode.BENCHMARK.value:
        raise ScoringRefusedError(f"run {run_id} is a product run: it has no hidden tests")
    _task_number(start)  # refused if the run is not about a benchmark task
    if not _is_final(own[-1].event_type):
        raise ScoringRefusedError(f"run {run_id} has not finished")
    return start


def _is_final(event_type: str) -> bool:
    """Say whether a benchmark run whose last event is of this type is over."""
    state = STATE_AFTER_EVENT.get(event_type, INTERRUPTED)
    return state != INTERRUPTED and is_final(state, Mode.BENCHMARK)


def _revisions(events: Sequence[Event], run_ids: Sequence[str]) -> list[RevisionKey]:
    """Return every saved revision of the runs, in the order they were saved."""
    starts = {start.ids.run_id: start for start in _starts(events) if start.ids.run_id in run_ids}
    revisions: list[RevisionKey] = []
    seen: set[tuple[str, int]] = set()
    for event in events:
        if event.event_type != RevisionCreated.event_type or event.run_id not in starts:
            continue
        saved = _read(event)
        if not isinstance(saved, RevisionCreated):
            continue
        if (event.run_id, saved.revision) in seen:
            raise ScoringRefusedError(f"run {event.run_id} has two revisions {saved.revision}")
        seen.add((event.run_id, saved.revision))
        start = starts[event.run_id]
        revisions.append(
            RevisionKey(
                run_id=event.run_id,
                task_id=_task_number(start),
                variant=start.variant,
                repetition=start.repetition,
                revision=saved.revision,
                code_hash=saved.code_hash,
            )
        )
    return revisions


def _with_code(
    artifacts: ArtifactStore, revisions: Sequence[RevisionKey]
) -> list[tuple[RevisionKey, str]]:
    """Pair every revision with its code from the artifact store."""
    found = []
    for revision in revisions:
        try:
            found.append((revision, artifacts.get_text(revision.code_hash)))
        except (KeyError, ArtifactCorruptedError):
            raise ScoringRefusedError(
                f"the code of revision {revision.revision} of run {revision.run_id} is "
                "missing from the artifact store or does not match its hash"
            ) from None
    return found


def _hidden_records(revisions: Sequence[tuple[RevisionKey, str]]) -> dict[int, HiddenRecord]:
    """Read the hidden record of every task before the first execution."""
    return {
        task_id: load_hidden_record(task_id)
        for task_id in sorted({revision.task_id for revision, _ in revisions})
    }


def _records_sha256(records: Mapping[int, HiddenRecord]) -> str:
    """Return one SHA-256 over the hidden records of a pass, in the order of their task IDs.

    It is taken over the records as this pass loaded them, not over the files again, so it
    names what the executions used. A new split gives every record a new marker, and so
    another hash.
    """
    digest = hashlib.sha256()
    for task_id in sorted(records):
        digest.update(canonical_json(records[task_id].model_dump()).encode("ascii") + b"\n")
    return digest.hexdigest()


@contextmanager
def _lock(state_dir: Path) -> Iterator[None]:
    """Hold the scorer's lock file while the block runs; refuse if another process holds it.

    Also refused: a state folder in which the file cannot be made or written, a read-only
    one or a full disk for example. The folder exists: the run-time database is in it.
    """
    path = state_dir / LOCK_FILE
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise ScoringRefusedError(
            f"another `devteam score` is running: {_lock_holder(path)} holds {path}. If that "
            "process is not running any more, it stopped without cleaning up: delete the "
            "file and score again"
        ) from None
    except OSError as error:  # for example a folder that this user cannot write to
        raise ScoringRefusedError(f"cannot make the lock file {path}: {error.strerror}") from None
    written = False
    try:  # the file is ours now; the `finally` removes it unless another lock took its place
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
                file.write(f"{os.getpid()}\n")
        except OSError as error:  # for example a full disk: the file exists, the write fails
            raise ScoringRefusedError(
                f"cannot write the lock file {path}: {error.strerror}"
            ) from None
        written = True
        yield
    finally:
        # Someone may have deleted our lock by hand and started another scorer: its lock
        # holds another process ID and is left alone.
        if not written or _lock_holder(path) == f"process {os.getpid()}":
            path.unlink(missing_ok=True)


def _lock_holder(path: Path) -> str:
    """Name the process that holds the lock file, by the process ID written in it.

    Anything else in the file is not repeated: a process ID is a few digits only. The file
    is empty for a moment, between its creation and the write of the process ID.
    """
    try:
        text = path.read_text(encoding="ascii").strip()
    except (OSError, ValueError):  # gone in the meantime, not readable, not ASCII
        text = ""
    is_process_id = text.isdigit() and len(text) <= MAX_PROCESS_ID_DIGITS
    return f"process {text}" if is_process_id else "an unknown process"


def _score(
    settings: Settings,
    target: Target,
    sandbox: Sandbox,
    image_check: Callable[[], str],
) -> int:
    """Score every revision in a new pass, finish it and compare it with the previous one.

    What an SQLite error of the scores database means depends on when it happens. Before
    the pass has started, the command is refused. During the pass, the pass stops and does
    not count. After the pass is finished it counts, and only its comparison is missing.
    The same holds for Ctrl-C: the database is asked whether the pass is finished, and if
    it is, the message says that it counts.
    """
    conditions = target.conditions
    path = scores_path(settings)
    try:
        with closing(open_scores(path)) as scores:
            earlier = finished_passes(scores, conditions.scope, conditions.target_id)
            pass_id = start_pass(scores, conditions)
            try:
                try:
                    solved = _score_revisions(scores, pass_id, target, sandbox, image_check)
                except sqlite3.Error as error:
                    raise ScoringStoppedError(
                        f"the scores database {path} failed: {error}"
                    ) from None
                print(
                    f"pass {pass_id} complete: {len(target.revisions)} revisions scored, "
                    f"{solved} of them pass both hidden suites. Scores: {path}"
                )
                try:
                    return _compare(scores, earlier, pass_id)
                except sqlite3.Error as error:
                    return _refuse(
                        f"pass {pass_id} is complete and counts, but it could not be compared "
                        f"with pass {earlier[-1]}: the scores database {path} failed: {error}. "
                        "A pass scored after this one is compared with it"
                    )
            except KeyboardInterrupt:
                # Whether the pass counts is what the database says, not where Ctrl-C came.
                if not _is_complete(scores, conditions, pass_id):
                    raise
                message = f"devteam score: stopped. Pass {pass_id} is complete and counts"
                if earlier:
                    message += f"; it may not have been compared with pass {earlier[-1]}"
                print(message, file=sys.stderr)
                return EXIT_STOPPED_BY_USER
    except sqlite3.Error as error:  # while opening it or starting the pass
        raise ScoringRefusedError(f"the scores database {path} cannot be used: {error}") from None


def _is_complete(scores: sqlite3.Connection, conditions: PassConditions, pass_id: int) -> bool:
    """Say whether the pass has its `finished_passes` row; False if that cannot be read.

    A connection sees its own rows before they are committed. With a transaction still
    open, the row of `finish_pass` may be rolled back, so the answer is False.
    """
    try:
        return not scores.in_transaction and pass_id in finished_passes(
            scores, conditions.scope, conditions.target_id
        )
    except sqlite3.Error:
        return False


def _compare(scores: sqlite3.Connection, earlier: Sequence[int], pass_id: int) -> int:
    """Compare a complete pass with the complete pass before it; return the exit code.

    `earlier` are the complete passes of the same sweep or run that were there before.
    """
    if not earlier:
        return 0
    differences = compare_passes(scores, earlier[-1], pass_id)
    if not differences:
        print(f"Same conditions and results as pass {earlier[-1]}.")
        return 0
    print(f"{len(differences)} difference(s) from pass {earlier[-1]}:")
    for line in differences:
        print(f"  {line}")
    return EXIT_DIFFERS


def _score_revisions(
    scores: sqlite3.Connection,
    pass_id: int,
    target: Target,
    sandbox: Sandbox,
    image_check: Callable[[], str],
) -> int:
    """Score every revision of a started pass and finish it; return how many are solved."""
    conditions = target.conditions
    what = f"{conditions.scope} {conditions.target_id}"
    print(f"pass {pass_id} of {what}: {len(target.revisions)} revisions to score", flush=True)
    if target.other_runs:
        print(
            f"{target.other_runs} run(s) of the sweep are for no entry of its manifest "
            "and are not scored"
        )
    solved = 0
    for number, (revision, code) in enumerate(target.revisions, start=1):
        try:
            record = target.records[revision.task_id]
            result = run_suites(code, record, sandbox, target.limits)
        except SandboxUnavailable as error:
            raise ScoringStoppedError(f"Docker failed: {error}") from None
        if result.image != conditions.image:
            raise ScoringStoppedError(
                f"the sandbox image changed during the pass: {conditions.image} became "
                f"{result.image}"
            )
        add_result(scores, pass_id, revision, result)
        solved += result.solved
        if number % PROGRESS_EVERY == 0:
            print(f"{number} of {len(target.revisions)} revisions scored", flush=True)
    _check_image_after(conditions.image, image_check)
    finish_pass(scores, pass_id, len(target.revisions))
    return solved


def _check_image_after(image: str, image_check: Callable[[], str]) -> None:
    """Stop the pass if the sandbox tag names another image now than when the pass began.

    The sandbox starts every container by its tag, so a rebuild of the tag during the pass
    would change the image of the later executions without any report showing it.
    """
    try:
        now = image_check()
    except SandboxUnavailable as error:
        raise ScoringStoppedError(f"Docker failed: {error}") from None
    if now != image:
        raise ScoringStoppedError(
            f"the sandbox image changed during the pass: {image} became {now}"
        )


def _refuse(message: str) -> int:
    """Print why the command stops, without a traceback, and return exit code 1."""
    print(f"devteam score: {message}", file=sys.stderr)
    return 1
