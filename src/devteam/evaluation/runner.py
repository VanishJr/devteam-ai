"""Resumable sweep over tasks, variants and repetitions (`devteam eval`).

A sweep is every chosen variant times every task of a frozen list times every repetition.
With `--limit N` it takes only the first N tasks of the dev list; an official sweep always
runs its whole list. `devteam eval --list dev --variants single-oneshot --repetitions 3`
starts one:

1. Checks, before anything is written: the variants exist and can run (only
   `single-oneshot` in v0.1, as in `devteam run`); the list can be read and every task has a
   public record; the settings fit benchmark mode. The held-out and extension lists are
   official: a run on them cannot be undone, so they also need `--official`.
2. The cost guard: the sweep is refused if runs times token cap times output price is more
   than the USD cap of the settings. The price comes from `devteam.llm.pricing`, and the
   output price is the higher one, so this bounds what the sweep can cost.
3. The manifest (`evaluation.manifest`) is written before the first model call. It fixes
   the official runs and their order: repetition by repetition, task by task, with the
   variants of each task interleaved in an order drawn from the seed.
4. The runs execute in manifest order, at the fixed concurrency of the manifest, each
   through `Engine.run_in_sweep`. A lock file keeps a second `devteam eval` off the sweep.
5. When every entry of the manifest has a run that counts, the sweep is closed:
   `closed.json` records those runs and the head of the event log, whose hash the command
   prints for `PROGRESS.md`. Only a closed sweep can be scored (`devteam score`, B-17).
   Otherwise the command names the entries that block closing.

Which run counts (docs/protocol.md, section 10). The highest start number of an entry is
taken over all its runs, with or without a final event. Only a run with that start number
and a final event counts. The runner never leaves two of them; if the log has two all the
same, the one that started first counts, so a later one cannot replace a known result.

Interrupted runs. An error that is not a result of the run leaves it without a final
event. It stops the sweep: no new run starts, the runs already going finish, and the
command exits with 1. Ctrl-C does the same and exits with 130; pressed again, it changes
nothing, because the command keeps the lock until those runs have ended. An error of the
command itself, such as a closed output pipe, stops the sweep in the same way. The command
never retries by itself, so an outage that lasts cannot make it spend or loop. The sweep
stays open, and `devteam eval --resume SWEEP_ID` goes on with every entry that has no run
that counts:

- An infrastructure failure of the first start voids the run: a provider outage that
  outlasts the gateway's retries, a Docker failure, or a host crash. The entry starts again
  with start number 2, reuses no answer of the voided run and gets a budget of its own.
- Anything else is continued under the same start number, with no extra budget: a second
  start after an infrastructure failure, however often one hits it, and a run stopped by a
  setup problem or a bug, such as a rejected key, once that is fixed. The engine answers
  every step that has a response from the call log, so no completed call is made again
  (protocol, section 4).

So no entry gets start number 3, and none gets a new start number after a final event. The
cause is recorded in `interrupted.json` when the run stops. A run without a final event and
without a record was left by a process that died. If its last model call failed for good
(`fatal_error` in the call log), that call was the cause; if not, it was a host crash.

The cost guard is applied again each time a sweep goes on, with the USD cap of the settings
as it is then and one more budget for each entry that has a second start or gets one now.

A sweep keeps its model, effort, token cap and prompt version. `--resume` refuses other
settings, and templates of another version than the sweep's logged calls.

Docker and the sandbox image are checked before the sweep starts, so that a missing image is
no Docker failure of a run. Do not build the image during a sweep (sandbox/image/README.md).

Run-time code: never imports scoring code and never reads scores.

Requirements (docs/requirements.md): E1, E2, E3, N5.
"""

import os
import secrets
import sqlite3
import sys
import threading
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import get_args

from devteam.agents.templates import TemplateError, load_templates
from devteam.benchmark.public import SplitName, load_public_task, load_task_ids
from devteam.config import Settings, SettingsError
from devteam.domain.events import TaskSubmitted, read_event
from devteam.domain.models import PublicTask
from devteam.evaluation.manifest import (
    Cause,
    CountedRun,
    EntryKey,
    InterruptedRun,
    ManifestEntry,
    SweepClosure,
    SweepFileError,
    SweepManifest,
    add_interruption,
    entry_key,
    entry_order,
    load_closure,
    load_interruptions,
    load_manifest,
    read_manifest,
    sweep_folder,
    write_closure,
    write_manifest,
)
from devteam.llm.call_log import read_calls
from devteam.llm.gateway import ProviderUnavailableError
from devteam.llm.pricing import UnknownModelError, cost_usd, price_of
from devteam.orchestrator.configs import get_variant
from devteam.orchestrator.engine import Engine, RunInterruptedError
from devteam.orchestrator.launch import build_engine, database_path
from devteam.orchestrator.state_machine import Mode, is_final
from devteam.sandbox.docker_runner import DockerSandbox, SandboxUnavailable
from devteam.storage.db import connect, migrate, utc_now
from devteam.storage.event_log import Event, EventLog
from devteam.storage.queries import INTERRUPTED, STATE_AFTER_EVENT

# Lists whose runs belong to the official evaluation. A run on them cannot be undone.
OFFICIAL_LISTS: tuple[SplitName, ...] = ("heldout_100", "extension")
LOCK_FILE = "lock"
PROGRESS_EVERY = 10  # print a progress line after this many finished runs
EXIT_STOPPED_BY_USER = 130


MAX_START = 2  # an entry gets a new start number only once (protocol, section 10)
MAX_PROCESS_ID_DIGITS = 10


class SweepRefusedError(Exception):
    """The sweep cannot start, continue or be closed. The message says why."""


@dataclass(frozen=True)
class SweepRun:
    """One run of an entry of the manifest, as the event log shows it."""

    run_id: str
    start: int
    final: bool


@dataclass(frozen=True)
class LogView:
    """What one checked read of the event log says about a sweep."""

    head_seq: int
    head_hash: str
    runs: Mapping[EntryKey, Sequence[SweepRun]]  # of manifest entries only, oldest first


def eval_command(
    *,
    task_list: SplitName | None = None,
    limit: int | None = None,
    variants: Sequence[str] | None = None,
    repetitions: int | None = None,
    seed: int | None = None,
    official: bool = False,
    resume: str | None = None,
    engine: Engine | None = None,
) -> int:
    """Run `devteam eval` and return its exit code.

    Either `task_list` with `variants` and `repetitions` (a new sweep), or `resume` with the
    id of an open sweep, whose manifest fixes everything else. `limit` takes only the first
    tasks of the dev list. `engine` exists for tests; the command builds the engine from the
    settings. Exit codes: 0 when the sweep is closed, 1 when it was refused or stopped by a
    failure, 130 when stopped by Ctrl-C.
    """
    try:
        settings = Settings()
    except (ValueError, OSError) as error:  # an invalid value, or a .env that cannot be read
        return _refuse(f"could not read the settings: {error}")
    prompt_version = None  # not checked for an engine of a test
    try:
        settings.check_benchmark_mode()
        if resume is None:
            manifest, tasks = _new_sweep(
                settings, task_list, limit, variants, repetitions, seed, official
            )
        else:
            if (task_list, limit, variants, repetitions, seed, official) != (
                None,
                None,
                None,
                None,
                None,
                False,
            ):
                raise SweepRefusedError(
                    "--resume takes no other option: the manifest of the sweep fixes them"
                )
            manifest = load_manifest(settings.state_dir, resume)
            if load_closure(settings.state_dir, resume) is not None:
                return _closed_already(resume)
            _check_settings_fit(settings, manifest)
            tasks = _public_tasks(manifest.task_ids)
        if engine is None:
            DockerSandbox().image_ref()  # Docker running and the image built, or refused here
            engine = build_engine(settings)
            prompt_version = load_templates().version
        if resume is None:
            path = write_manifest(settings.state_dir, manifest)
            print(
                f"sweep {manifest.sweep_id}: {len(manifest.entries)} runs, at most USD "
                f"{manifest.cost_bound_usd}, {manifest.concurrency} at a time. Manifest: {path}",
                flush=True,
            )
    except (
        SweepRefusedError,
        SweepFileError,
        SettingsError,
        TemplateError,
        SandboxUnavailable,
    ) as error:
        return _refuse(str(error))
    except OSError as error:  # a folder that cannot be made, a file that cannot be written
        return _refuse(f"{type(error).__name__}: {error}")
    except KeyboardInterrupt:
        print("devteam eval: stopped before the first run", file=sys.stderr)
        return EXIT_STOPPED_BY_USER
    try:
        return _drive(settings, manifest, tasks, engine, prompt_version)
    except (SweepRefusedError, SweepFileError) as error:
        return _refuse(str(error))
    except (OSError, sqlite3.Error) as error:  # for example a full disk
        return _refuse(f"{type(error).__name__}: {error}")
    except KeyboardInterrupt:  # outside the runs, which handle Ctrl-C themselves
        print(
            f"devteam eval: stopped. `uv run devteam eval --resume {manifest.sweep_id}` goes on, "
            "or says that the sweep is closed",
            file=sys.stderr,
        )
        return EXIT_STOPPED_BY_USER


def _new_sweep(
    settings: Settings,
    task_list: SplitName | None,
    limit: int | None,
    variants: Sequence[str] | None,
    repetitions: int | None,
    seed: int | None,
    official: bool,
) -> tuple[SweepManifest, dict[int, PublicTask]]:
    """Check a new sweep and build its manifest. Nothing is written here."""
    if task_list is None or not variants or repetitions is None:
        raise SweepRefusedError("a new sweep needs --list, --variants and --repetitions")
    if task_list not in get_args(SplitName):
        raise SweepRefusedError(f"unknown task list {task_list!r}")
    if task_list in OFFICIAL_LISTS and not official:
        raise SweepRefusedError(
            f"splits/{task_list}.txt belongs to the official evaluation, and a run on it "
            "cannot be undone: tag the protocol first (docs/protocol.md, section 10), then "
            "add --official"
        )
    if official and task_list not in OFFICIAL_LISTS:
        raise SweepRefusedError(f"--official is for {' and '.join(OFFICIAL_LISTS)} only")
    if limit is not None and task_list in OFFICIAL_LISTS:
        raise SweepRefusedError(
            "--limit is for the dev list: an official sweep runs its whole list"
        )
    if limit is not None and (type(limit) is not int or limit < 1):
        raise SweepRefusedError(f"--limit must be 1 or more, got {limit!r}")
    if type(repetitions) is not int or repetitions < 1:
        raise SweepRefusedError(f"--repetitions must be 1 or more, got {repetitions!r}")
    if seed is not None and (type(seed) is not int or seed < 0):
        raise SweepRefusedError(f"--seed must be a whole number from 0 up, got {seed!r}")
    names = _check_variants(variants)

    try:
        task_ids = load_task_ids(task_list)
    except (OSError, ValueError) as error:  # missing, not readable, not whole numbers
        raise SweepRefusedError(f"cannot read splits/{task_list}.txt: {error}") from None
    if not task_ids:
        raise SweepRefusedError(f"splits/{task_list}.txt holds no task")
    if len(set(task_ids)) != len(task_ids):
        raise SweepRefusedError(f"splits/{task_list}.txt names a task twice")
    if limit is not None:
        if limit > len(task_ids):
            raise SweepRefusedError(
                f"--limit {limit} is more than the {len(task_ids)} tasks of splits/{task_list}.txt"
            )
        task_ids = task_ids[:limit]
    tasks = _public_tasks(task_ids)

    runs = len(task_ids) * len(names) * repetitions
    bound = _cost_bound(settings, runs)
    cap = Decimal(str(settings.max_sweep_usd))
    if bound > cap:
        output_price = price_of(settings.model).output_usd_per_million
        raise SweepRefusedError(
            f"the sweep could cost up to USD {bound}: {runs} runs x "
            f"{settings.token_cap_per_run} tokens x USD {output_price} per million output "
            f"tokens of {settings.model}. That is more than the cap DEVTEAM_MAX_SWEEP_USD = "
            f"{cap}. Choose fewer tasks, variants or repetitions; the cap is a team decision"
        )
    seed = secrets.randbelow(2**32) if seed is None else seed
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    manifest = SweepManifest(
        sweep_id=f"sweep-{stamp}-{secrets.token_hex(4)}",
        created_at=utc_now(),
        task_list=task_list,
        task_ids=task_ids,
        variants=names,
        repetitions=repetitions,
        seed=seed,
        model=settings.model,
        effort=settings.effort,
        token_cap=settings.token_cap_per_run,
        concurrency=settings.sweep_concurrency,
        max_sweep_usd=str(cap),
        cost_bound_usd=str(bound),
        entries=entry_order(task_ids, names, repetitions, seed),
    )
    return manifest, tasks


def _check_variants(variants: Sequence[str]) -> list[str]:
    """Return the variant names if every one exists, can run and is named once."""
    names = list(variants)
    if len(set(names)) != len(names):
        raise SweepRefusedError("a variant is named twice in --variants")
    for name in names:
        try:
            config = get_variant(name)
        except ValueError as error:
            raise SweepRefusedError(str(error)) from None
        if config.iterative:
            raise SweepRefusedError(
                f"{name} needs the loop, which arrives with B-22; only single-oneshot runs in v0.1"
            )
    return names


def _cost_bound(settings: Settings, runs: int) -> Decimal:
    """Return runs x token cap x output price, the most the sweep can cost (protocol, section 4).

    Every token is priced as an output token, which costs more than an input token.
    """
    try:
        return cost_usd(
            settings.model, input_tokens=0, output_tokens=runs * settings.token_cap_per_run
        )
    except UnknownModelError as error:
        raise SweepRefusedError(str(error)) from None


def _public_tasks(task_ids: Sequence[int]) -> dict[int, PublicTask]:
    """Read the public record of every task, before any run starts."""
    tasks = {}
    for task_id in task_ids:
        try:
            tasks[task_id] = load_public_task(task_id)
        except (OSError, ValueError) as error:  # no record, a bad record, a folder not readable
            raise SweepRefusedError(f"task {task_id}: {error}") from None
    return tasks


def _check_settings_fit(settings: Settings, manifest: SweepManifest) -> None:
    """Refuse to resume a sweep with a model, effort or token cap other than its manifest's."""
    current = {
        "DEVTEAM_MODEL": (settings.model, manifest.model),
        "DEVTEAM_EFFORT": (settings.effort, manifest.effort),
        "DEVTEAM_TOKEN_CAP_PER_RUN": (settings.token_cap_per_run, manifest.token_cap),
    }
    differ = [
        f"{name} is {now!r}, the manifest has {then!r}"
        for name, (now, then) in current.items()
        if now != then
    ]
    if differ:
        raise SweepRefusedError(
            f"the settings do not fit sweep {manifest.sweep_id}: {'; '.join(differ)}"
        )


def _check_prompt_version(settings: Settings, sweep_id: str, version: str) -> None:
    """Refuse to go on with a sweep whose logged calls used templates of another version."""
    database = database_path(settings)
    if not database.exists():  # no call of any sweep yet
        return
    with closing(connect(database)) as conn:
        migrate(conn)
        used = {call.request.prompt_version for call in read_calls(conn, sweep_id)}
    if used - {version}:
        raise SweepRefusedError(
            f"the prompt templates have version {version!r}, but sweep {sweep_id} has calls with "
            f"{', '.join(repr(name) for name in sorted(used - {version}))}. A sweep uses one "
            "version: put the templates back, or start a new sweep"
        )


def _drive(
    settings: Settings,
    manifest: SweepManifest,
    tasks: dict[int, PublicTask],
    engine: Engine,
    prompt_version: str | None,
) -> int:
    """Run what a sweep still needs, under its lock, and close it if every entry is done."""
    state_dir, sweep_id = settings.state_dir, manifest.sweep_id
    with _lock(sweep_folder(state_dir, sweep_id)):
        # Again under the lock: another process may have closed the sweep in the meantime.
        if load_closure(state_dir, sweep_id) is not None:
            return _closed_already(sweep_id)
        view = _read_log(settings, manifest)
        _record_left_runs(settings, manifest, view)
        todo = _next_starts(manifest, view, load_interruptions(state_dir, sweep_id))
        if todo:  # with nothing left to run, the sweep is only closed
            _check_cost_again(settings, manifest, view, todo)
            if prompt_version is not None:
                _check_prompt_version(settings, sweep_id, prompt_version)
        print(f"sweep {sweep_id}: {len(todo)} of {len(manifest.entries)} runs to go", flush=True)
        stopped_by_user = _run_entries(engine, manifest, tasks, todo, state_dir)
        view = _read_log(settings, manifest)
        blocking = [entry for entry in manifest.entries if _counted(view, entry) is None]
        if blocking:
            print(
                f"sweep {sweep_id} stays open: {len(blocking)} of {len(manifest.entries)} "
                f"entries have no run that counts.\n{_list_entries(blocking)}\n"
                f"Continue with `uv run devteam eval --resume {sweep_id}`.",
                file=sys.stderr,
            )
            return EXIT_STOPPED_BY_USER if stopped_by_user else 1
        _close(settings, manifest, view)
    print(
        f"sweep {sweep_id} closed: every entry has a run that counts. Head of the event log: "
        f"seq {view.head_seq}, hash {view.head_hash}. Record the hash in PROGRESS.md."
    )
    return 0


def _closed_already(sweep_id: str) -> int:
    """Say that a sweep is closed, which is no failure, and return exit code 0."""
    print(f"sweep {sweep_id} is closed already: nothing to run")
    return 0


def _read_log(settings: Settings, manifest: SweepManifest) -> LogView:
    """Read the event log once, check its hash chain, and find the runs of the sweep in it.

    A run belongs to an entry if its `task_submitted` names the sweep and the entry. A run
    that names the sweep for anything else is left out: it is no official run.
    """
    database = database_path(settings)
    if not database.exists():  # no run of any sweep has started yet
        return LogView(0, "", {})
    try:
        with closing(connect(database)) as conn:
            migrate(conn)
            check, events = EventLog(conn).read_verified()
        runs = _find_runs(events, manifest)
    # A payload that the engine did not write this way. Nothing of it is quoted.
    except (ValueError, TypeError, RecursionError):
        raise SweepRefusedError("the event log holds an event that cannot be read") from None
    if not check.ok:
        raise SweepRefusedError(
            f"the event log fails its hash check at event {check.bad_seq}: {check.problem}"
        )
    return LogView(check.events_checked, check.head_hash, runs)


def _find_runs(events: Sequence[Event], manifest: SweepManifest) -> dict[EntryKey, list[SweepRun]]:
    """Return the runs of every entry of the manifest that has one, oldest first."""
    entries = {
        (str(entry.task_id), entry.variant, entry.repetition): entry_key(entry)
        for entry in manifest.entries
    }
    starts: dict[str, tuple[EntryKey, int]] = {}
    last_event: dict[str, str] = {}
    for event in events:
        if event.event_type == TaskSubmitted.event_type:
            submitted = read_event(event)
            if isinstance(submitted, TaskSubmitted) and submitted.sweep_id == manifest.sweep_id:
                named = (submitted.ids.task_id, submitted.variant, submitted.repetition or 1)
                if named in entries:
                    # A first start stores no start number.
                    starts[submitted.ids.run_id] = (entries[named], submitted.start or 1)
        if event.run_id in starts:
            last_event[event.run_id] = event.event_type
    runs = defaultdict(list)
    for run_id, (key, start) in starts.items():
        state = STATE_AFTER_EVENT.get(last_event[run_id], INTERRUPTED)
        final = state != INTERRUPTED and is_final(state, Mode.BENCHMARK)
        runs[key].append(SweepRun(run_id, start, final))
    return dict(runs)


def _counted(view: LogView, entry: ManifestEntry) -> SweepRun | None:
    """Return the run that counts for an entry (protocol, section 10), or None."""
    runs = view.runs.get(entry_key(entry), [])
    highest = max((run.start for run in runs), default=1)
    return next((run for run in runs if run.final and run.start == highest), None)


def _record_left_runs(settings: Settings, manifest: SweepManifest, view: LogView) -> None:
    """Record why a run stopped if the process that ran it could not.

    The runner holds the sweep's lock, so a run without a final event is not going on. If
    the last call of its key failed for good, that error stopped it. Otherwise the process
    was gone before the run ended: a host crash.
    """
    recorded = {run.run_id for run in load_interruptions(settings.state_dir, manifest.sweep_id)}
    left = [
        (key, run)
        for key, runs in view.runs.items()
        for run in runs
        if not run.final and run.run_id not in recorded
    ]
    if not left:
        return
    with closing(connect(database_path(settings))) as conn:
        calls = read_calls(conn, manifest.sweep_id)  # oldest first: the last one stays
    last_outcome = {
        (call.run.task_id, call.run.variant, call.run.repetition, call.run.start or 1): call.outcome
        for call in calls
    }
    for (task_id, variant, repetition), run in left:
        failed = last_outcome.get((str(task_id), variant, repetition, run.start)) == "fatal_error"
        interrupted = InterruptedRun(
            task_id=task_id,
            variant=variant,
            repetition=repetition,
            start=run.start,
            run_id=run.run_id,
            cause="other" if failed else "host_crash",
            error="found later: its last model call failed for good"
            if failed
            else "found later: no final event and no record of an error",
            recorded_at=utc_now(),
        )
        add_interruption(settings.state_dir, manifest.sweep_id, interrupted)


def _next_starts(
    manifest: SweepManifest, view: LogView, interruptions: Sequence[InterruptedRun]
) -> list[tuple[ManifestEntry, int]]:
    """Return every entry without a run that counts, with the start number to run it under."""
    voided = {run.run_id for run in interruptions if run.voided}
    todo = []
    for entry in manifest.entries:
        if _counted(view, entry) is not None:
            continue
        runs = view.runs.get(entry_key(entry), [])
        start = max((run.start for run in runs), default=1)
        if start > MAX_START:
            raise SweepRefusedError(
                f"{_entry_text(entry)} has a run with start number {start}, which this runner "
                "never gives out: an entry gets a new start number only once "
                "(docs/protocol.md, section 10)"
            )
        # If the highest start is 1, no run of the entry is final: it would count.
        if start == 1 and any(run.run_id in voided for run in runs):
            start = 2
        todo.append((entry, start))
    return todo


def _check_cost_again(
    settings: Settings,
    manifest: SweepManifest,
    view: LogView,
    todo: Sequence[tuple[ManifestEntry, int]],
) -> None:
    """Apply the cost guard to the whole sweep before it goes on.

    The sweep can cost one more budget for every entry that has a second start or gets one
    now. The cap is the one of the settings today: it may be lower than at the start.
    """
    before = {key for key, runs in view.runs.items() if any(run.start > 1 for run in runs)}
    second = before | {entry_key(entry) for entry, start in todo if start > 1}
    bound = _cost_bound(settings, len(manifest.entries) + len(second))
    cap = Decimal(str(settings.max_sweep_usd))
    if bound > cap:
        raise SweepRefusedError(
            f"sweep {manifest.sweep_id} could cost up to USD {bound}: {len(manifest.entries)} "
            f"entries and {len(second)} second starts, each with a budget of its own. That is "
            f"more than the cap DEVTEAM_MAX_SWEEP_USD = {cap}. Nothing was run; the cap is a "
            "team decision"
        )
    if second != before:
        print(f"{len(second)} entries have a second start: the sweep costs at most USD {bound} now")


def _cause(error: RunInterruptedError) -> Cause:
    """Say why a run was interrupted, from the original error behind `RunInterruptedError`."""
    if isinstance(error.__cause__, ProviderUnavailableError):
        return "provider_outage"
    if isinstance(error.__cause__, SandboxUnavailable):
        return "docker_failure"
    return "other"


def _error_text(error: BaseException | None) -> str:
    """Return type and message of an error, with half characters escaped so UTF-8 can hold it."""
    text = f"{type(error).__name__}: {error}"
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _run_entries(
    engine: Engine,
    manifest: SweepManifest,
    tasks: dict[int, PublicTask],
    todo: Sequence[tuple[ManifestEntry, int]],
    state_dir: Path,
) -> bool:
    """Run `todo` in order, `manifest.concurrency` at a time. Return True on Ctrl-C.

    The first run that fails stops the sweep: no entry starts after it, and the runs already
    going finish. The failing worker raises the stop flag itself, before its thread takes
    the next entry, so nothing starts after a failure, whatever the main thread is doing.
    However this function ends, also by an error of its own such as a closed output pipe, no
    run is going any more and none starts later: the caller gives the lock back then.
    """
    stop = threading.Event()
    recording = threading.Lock()  # one thread at a time rewrites interrupted.json

    def run(entry: ManifestEntry, start: int) -> bool:
        """Run one entry. Return False if the sweep was stopped before it could start."""
        if stop.is_set():
            return False
        try:
            engine.run_in_sweep(
                tasks[entry.task_id],
                sweep_id=manifest.sweep_id,
                variant=entry.variant,
                repetition=entry.repetition,
                start=start,
            )
        except RunInterruptedError as error:
            stop.set()
            interrupted = InterruptedRun(
                **entry.model_dump(),
                start=start,
                run_id=error.run_id,
                cause=_cause(error),
                error=_error_text(error.__cause__),
                recorded_at=utc_now(),
            )
            try:
                with recording:
                    add_interruption(state_dir, manifest.sweep_id, interrupted)
            except (OSError, SweepFileError) as problem:
                # The error of the run matters more; the next start finds the run again.
                print(f"could not record the interrupted run: {problem}", file=sys.stderr)
            raise
        except BaseException:
            stop.set()
            raise
        return True

    executor = ThreadPoolExecutor(max_workers=manifest.concurrency)
    futures: dict[Future[bool], tuple[ManifestEntry, int]] = {}
    finished = 0
    failures_shown: set[Future[bool]] = set()
    stopped_by_user = False
    try:
        for entry, start in todo:
            futures[executor.submit(run, entry, start)] = (entry, start)
        for future in as_completed(futures):
            error = future.exception()
            if error is not None:
                failures_shown.add(future)
                print(_failure(*futures[future], error), file=sys.stderr, flush=True)
            elif future.result():
                finished += 1
                if finished % PROGRESS_EVERY == 0 or finished == len(todo):
                    print(f"{finished} of {len(todo)} runs finished", flush=True)
    except KeyboardInterrupt:
        stopped_by_user = True
        stop.set()
        print(
            "stopping: waiting for the runs already going to end, which can take minutes. "
            "Ctrl-C again does not end them sooner",
            file=sys.stderr,
            flush=True,
        )
    finally:
        stop.set()
        _wait_for_runs(executor)
    for future, (entry, start) in futures.items():  # what failed during the wait
        if future.cancelled() or future in failures_shown:
            continue
        error = future.exception()
        if error is not None:
            print(_failure(entry, start, error), file=sys.stderr, flush=True)
    return stopped_by_user


def _wait_for_runs(executor: ThreadPoolExecutor) -> None:
    """Drop the runs that have not started and wait until those already going have ended.

    Ctrl-C does not end the wait: a run that went on without the sweep's lock could meet a
    second runner that takes it for a dead one and starts its entry again.
    """
    while True:
        try:
            executor.shutdown(wait=True, cancel_futures=True)
            return
        except KeyboardInterrupt:
            continue


def _failure(entry: ManifestEntry, start: int, error: BaseException) -> str:
    """Describe a run that failed, with its cause and what `--resume` will do about it."""
    where = _entry_text(entry)
    if not isinstance(error, RunInterruptedError):
        return f"{where}: the run did not start: {_error_text(error)}"
    kind = _cause(error)
    if kind == "other":
        then = "a setup problem or a bug, not a result: fix it, then resume"
    elif start == 1:
        then = f"an infrastructure failure ({kind}): the run is voided and starts again fresh"
    else:
        then = f"an infrastructure failure ({kind}): start {start} will be continued"
    return f"{where}: {error}. Cause: {_error_text(error.__cause__)}. This is {then}"


def _entry_text(entry: ManifestEntry) -> str:
    """Name an entry of the manifest in words."""
    return f"task {entry.task_id}, {entry.variant}, repetition {entry.repetition}"


def _list_entries(entries: Sequence[ManifestEntry]) -> str:
    """Name every entry, one line for each variant and repetition."""
    tasks = defaultdict(list)
    for entry in entries:
        tasks[(entry.variant, entry.repetition)].append(str(entry.task_id))
    return "\n".join(
        f"  {variant}, repetition {repetition}: task {', '.join(task_ids)}"
        for (variant, repetition), task_ids in tasks.items()
    )


def _close(settings: Settings, manifest: SweepManifest, view: LogView) -> None:
    """Write the closing record: the manifest's hash, the head of the log and the runs.

    The head and the runs come from the same read of the log, so the head covers every
    event of the runs that are named.
    """
    stored, manifest_hash = read_manifest(settings.state_dir, manifest.sweep_id)
    if stored != manifest:
        raise SweepRefusedError(
            f"the manifest of sweep {manifest.sweep_id} changed while it was running"
        )
    counted = [
        CountedRun(**entry.model_dump(), run_id=run.run_id)
        for entry in manifest.entries
        if (run := _counted(view, entry)) is not None
    ]
    closure = SweepClosure(
        sweep_id=manifest.sweep_id,
        manifest_sha256=manifest_hash,
        head_seq=view.head_seq,
        head_hash=view.head_hash,
        closed_at=utc_now(),
        runs=counted,
    )
    write_closure(settings.state_dir, closure)


@contextmanager
def _lock(folder: Path) -> Iterator[None]:
    """Hold the sweep's lock file while the block runs; refuse if another process holds it."""
    path = folder / LOCK_FILE
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise SweepRefusedError(
            f"another `devteam eval` is driving this sweep: {_lock_holder(path)} holds {path}. "
            "If that process is not running any more, it stopped without cleaning up: delete "
            "the file and resume"
        ) from None
    written = False
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(f"{os.getpid()}\n")
        written = True
        yield
    finally:
        # Someone may have deleted our lock by hand and started another runner: its lock
        # holds another process ID and is left alone.
        if not written or _lock_holder(path) == f"process {os.getpid()}":
            path.unlink(missing_ok=True)


def _lock_holder(path: Path) -> str:
    """Name the process in the lock file. Anything but a process ID is not repeated."""
    try:
        text = path.read_text(encoding="ascii").strip()
    except (OSError, ValueError):  # gone in the meantime, not readable, not ASCII
        text = ""
    is_process_id = text.isdigit() and len(text) <= MAX_PROCESS_ID_DIGITS
    return f"process {text}" if is_process_id else "an unknown process"


def _refuse(message: str) -> int:
    """Print why the command stops, without a traceback, and return exit code 1."""
    print(f"devteam eval: {message}", file=sys.stderr)
    return 1
