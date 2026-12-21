"""Run saved code revisions against the hidden tests in the sandbox (`devteam score`).

`devteam score --sweep SWEEP_ID` scores a closed sweep; `devteam score --run RUN_ID` scores
one finished benchmark run. Both run every saved revision (every `revision_created` event)
against both hidden suites with the harness of B-07, one execution at a time
(docs/protocol.md, section 10), and store the results in the scores database
(`scoring.scores`), never in the run-time database.

What is refused, before anything is written:

- A sweep that is not closed. Closing (`devteam eval`, B-18) records the SHA-256 of the
  manifest and the head of the event log. The manifest must still have that hash, the
  event log must still hold that head (`EventLog.verify`), and no event of the sweep may
  come after it. So all generation of a sweep is over before its scoring starts (protocol,
  section 9).
- A run that has not finished, a product run (it has no hidden tests), and a run of a sweep
  that is not closed.
- A task without a valid hidden record: every record is read before the first execution.
- Docker that is not running or a sandbox image that is not built.

Each command is a new pass of the scores database. A pass counts only when it is complete.
Docker failing during the pass, the sandbox image changing during the pass, or Ctrl-C stops
it with nothing counted, and the next command starts a new pass. When a pass is complete,
it is compared with the previous complete pass of the same sweep or run, and every
difference is printed: the protocol scores a sweep twice and compares the two passes.

Nothing flows back to the agents: no run-time module may import this module
(`uv run lint-imports`), and the output names runs, revisions and suites, never tests.

Requirements (docs/requirements.md): F8, N4, N7, E1.
"""

import sys
from collections.abc import Sequence
from contextlib import closing

from devteam.config import Settings
from devteam.domain.events import RevisionCreated, TaskSubmitted, read_event
from devteam.evaluation.manifest import (
    SweepFileError,
    load_closure,
    load_manifest,
    manifest_sha256,
)
from devteam.orchestrator.launch import database_path
from devteam.orchestrator.state_machine import Mode, is_final
from devteam.sandbox.base import Sandbox
from devteam.sandbox.docker_runner import DockerSandbox, SandboxUnavailable
from devteam.scoring.harness import run_suites, scoring_limits
from devteam.scoring.hidden_store import HiddenDataError, HiddenRecord, load_hidden_record
from devteam.scoring.scores import (
    RevisionKey,
    Scope,
    ScoresDatabaseError,
    SuiteScore,
    add_result,
    compare,
    finish_pass,
    finished_passes,
    open_scores,
    read_pass,
    scores_path,
    start_pass,
)
from devteam.storage.artifacts import ArtifactCorruptedError, ArtifactStore
from devteam.storage.db import connect, migrate
from devteam.storage.event_log import Event, EventLog
from devteam.storage.queries import INTERRUPTED, STATE_AFTER_EVENT

PROGRESS_EVERY = 10  # print a progress line after this many scored revisions
EXIT_STOPPED_BY_USER = 130


class ScoringRefusedError(Exception):
    """The sweep or run cannot be scored. The message says why; nothing was written."""


class ScoringStoppedError(Exception):
    """A pass stopped part way. Its rows stay, but the pass is not complete and never counts."""


def score_command(
    *,
    sweep: str | None = None,
    run: str | None = None,
    sandbox: Sandbox | None = None,
    image: str | None = None,
) -> int:
    """Run `devteam score` and return its exit code.

    Exactly one of `sweep` (a sweep id) and `run` (a run id). `sandbox` and `image` exist for
    tests; the command uses Docker and the image it reports. Exit codes: 0 when the pass is
    complete, 1 when scoring was refused or stopped, 130 when stopped by Ctrl-C.
    """
    if (sweep is None) == (run is None):
        return _refuse("give either --sweep or --run")
    try:
        settings = Settings()
    except (ValueError, OSError) as error:  # an invalid value, or a .env that cannot be read
        return _refuse(f"could not read the settings: {error}")
    try:
        scope, target, head, revisions = _what_to_score(settings, sweep, run)
        records = _hidden_records(revisions)
        if sandbox is None:
            sandbox = DockerSandbox()
            image = sandbox.image_ref()  # Docker running and the image built, or refused here
        if image is None:
            raise ScoringRefusedError("a sandbox other than Docker needs its image named")
    except (ScoringRefusedError, SweepFileError, HiddenDataError, SandboxUnavailable) as error:
        return _refuse(str(error))
    try:
        return _score(settings, scope, target, head, revisions, records, sandbox, image)
    except ScoresDatabaseError as error:
        return _refuse(str(error))
    except ScoringStoppedError as error:
        return _refuse(f"{error}. The pass is not complete and does not count; score again")
    except KeyboardInterrupt:
        print(
            "devteam score: stopped. The pass is not complete and does not count; score again",
            file=sys.stderr,
        )
        return EXIT_STOPPED_BY_USER


def _what_to_score(
    settings: Settings, sweep: str | None, run: str | None
) -> tuple[Scope, str, tuple[int, str], list[tuple[RevisionKey, str]]]:
    """Check the sweep or run; return its scope, id, event log head and revisions with code.

    The code of every revision is read here, so a missing or damaged artifact refuses the
    whole command before a pass starts.
    """
    if sweep is not None:
        load_manifest(settings.state_dir, sweep)  # a malformed id or no manifest: refused first
    database = database_path(settings)
    if not database.exists():
        raise ScoringRefusedError(f"there is no run yet: {database} does not exist")
    with closing(connect(database)) as conn:
        migrate(conn)
        log = EventLog(conn)
        events = log.read_all()
        scope: Scope
        if sweep is not None:
            scope, target = "sweep", sweep
            head = _check_closed(settings, log, events, sweep)
            run_ids = [start.ids.run_id for start in _starts(events) if start.sweep_id == sweep]
        else:
            scope, target = "run", str(run)
            start = _finished_benchmark_run(events, target)
            if start.sweep_id is not None:
                head = _check_closed(settings, log, events, start.sweep_id)
            else:
                head = log.head()
            run_ids = [target]
        artifacts = ArtifactStore(conn)
        revisions = []
        for revision in _revisions(events, run_ids):
            try:
                revisions.append((revision, artifacts.get_text(revision.code_hash)))
            except (KeyError, ArtifactCorruptedError):
                raise ScoringRefusedError(
                    f"the code of revision {revision.revision} of run {revision.run_id} is "
                    "missing from the artifact store or does not match its hash"
                ) from None
        return scope, target, head, revisions


def _check_closed(
    settings: Settings, log: EventLog, events: Sequence[Event], sweep_id: str
) -> tuple[int, str]:
    """Return the recorded head of a closed sweep; refuse a sweep that is not closed."""
    manifest = load_manifest(settings.state_dir, sweep_id)
    closure = load_closure(settings.state_dir, sweep_id)
    if closure is None:
        raise ScoringRefusedError(
            f"sweep {sweep_id} is not closed. Only a closed sweep can be scored: the sweep "
            "runner closes a sweep when every run in its manifest is final"
        )
    if closure.manifest_sha256 != manifest_sha256(settings.state_dir, sweep_id):
        raise ScoringRefusedError(f"the manifest of sweep {sweep_id} changed after it was closed")
    if not closure.matches(manifest):
        raise ScoringRefusedError(
            f"the closing record of sweep {sweep_id} does not fit its manifest"
        )
    head = (closure.head_seq, closure.head_hash)
    check = log.verify(head)
    if not check.ok:
        raise ScoringRefusedError(
            f"the event log does not hold the head recorded when sweep {sweep_id} was closed: "
            f"event {check.bad_seq}: {check.problem}"
        )
    later = [event.seq for event in events if event.project_id == sweep_id and event.seq > head[0]]
    if later:
        raise ScoringRefusedError(
            f"sweep {sweep_id} has events after it was closed, from event {later[0]} on"
        )
    return head


def _starts(events: Sequence[Event]) -> list[TaskSubmitted]:
    """Return the `task_submitted` event of every run, oldest first."""
    starts = []
    for event in events:
        if event.event_type == TaskSubmitted.event_type:
            start = read_event(event)
            if isinstance(start, TaskSubmitted):
                starts.append(start)
    return starts


def _finished_benchmark_run(events: Sequence[Event], run_id: str) -> TaskSubmitted:
    """Return the start of a finished benchmark run; refuse any other run."""
    own = [event for event in events if event.run_id == run_id]
    if not own:
        raise ScoringRefusedError(f"there is no run {run_id!r} in the event log")
    start = read_event(own[0])
    if not isinstance(start, TaskSubmitted):
        raise ScoringRefusedError(f"run {run_id} does not start with task_submitted")
    if start.mode != Mode.BENCHMARK.value:
        raise ScoringRefusedError(f"run {run_id} is a product run: it has no hidden tests")
    state = STATE_AFTER_EVENT.get(own[-1].event_type, INTERRUPTED)
    if state == INTERRUPTED or not is_final(state, Mode.BENCHMARK):
        raise ScoringRefusedError(f"run {run_id} has not finished")
    return start


def _revisions(events: Sequence[Event], run_ids: Sequence[str]) -> list[RevisionKey]:
    """Return every saved revision of the runs, in the order they were saved."""
    starts = {start.ids.run_id: start for start in _starts(events) if start.ids.run_id in run_ids}
    revisions = []
    for event in events:
        if event.event_type != RevisionCreated.event_type or event.run_id not in starts:
            continue
        saved = read_event(event)
        if not isinstance(saved, RevisionCreated):
            continue
        start = starts[event.run_id]
        try:
            task_id = int(start.ids.task_id)
        except ValueError:
            raise ScoringRefusedError(
                f"run {event.run_id} is not about a benchmark task: its task id is not a number"
            ) from None
        revisions.append(
            RevisionKey(
                run_id=event.run_id,
                task_id=task_id,
                variant=start.variant,
                repetition=start.repetition,
                revision=saved.revision,
                code_hash=saved.code_hash,
            )
        )
    return revisions


def _hidden_records(revisions: Sequence[tuple[RevisionKey, str]]) -> dict[int, HiddenRecord]:
    """Read the hidden record of every task before the first execution."""
    return {
        task_id: load_hidden_record(task_id)
        for task_id in sorted({revision.task_id for revision, _ in revisions})
    }


def _score(
    settings: Settings,
    scope: Scope,
    target: str,
    head: tuple[int, str],
    revisions: Sequence[tuple[RevisionKey, str]],
    records: dict[int, HiddenRecord],
    sandbox: Sandbox,
    image: str,
) -> int:
    """Score every revision in a new pass, finish the pass and compare it with the last one."""
    limits = scoring_limits(settings)
    path = scores_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(open_scores(path)) as scores:
        earlier = finished_passes(scores, scope, target)
        pass_id = start_pass(
            scores,
            scope=scope,
            target_id=target,
            head=head,
            image=image,
            scoring_timeout_s=limits.timeout_s,
        )
        print(
            f"pass {pass_id} of {scope} {target}: {len(revisions)} revisions to score", flush=True
        )
        solved = 0
        for number, (revision, code) in enumerate(revisions, start=1):
            try:
                result = run_suites(code, records[revision.task_id], sandbox, limits)
            except SandboxUnavailable as error:
                raise ScoringStoppedError(f"Docker failed: {error}") from None
            if result.image != image:
                raise ScoringStoppedError(
                    f"the sandbox image changed during the pass: {image} became {result.image}"
                )
            add_result(scores, pass_id, revision, result)
            solved += result.solved
            if number % PROGRESS_EVERY == 0:
                print(f"{number} of {len(revisions)} revisions scored", flush=True)
        finish_pass(scores, pass_id, len(revisions))
        print(
            f"pass {pass_id} complete: {len(revisions)} revisions scored, {solved} of them pass "
            f"both hidden suites. Scores: {path}"
        )
        if earlier:
            _print_comparison(
                read_pass(scores, earlier[-1]), read_pass(scores, pass_id), earlier[-1]
            )
    return 0


def _print_comparison(
    earlier: Sequence[SuiteScore], later: Sequence[SuiteScore], earlier_id: int
) -> None:
    """Print how this pass differs from the previous complete pass."""
    differences = compare(earlier, later)
    if not differences:
        print(f"Same results as pass {earlier_id}.")
        return
    print(f"{len(differences)} difference(s) from pass {earlier_id}:")
    for line in differences:
        print(f"  {line}")


def _refuse(message: str) -> int:
    """Print why the command stops, without a traceback, and return exit code 1."""
    print(f"devteam score: {message}", file=sys.stderr)
    return 1
