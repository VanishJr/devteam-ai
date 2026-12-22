"""The engine: drives a run through the state machine and writes one event per step.

The dashboard and the CLI start runs through `start_run` and never drive the state
machine themselves. Its signature is fixed in docs/implementation-plan.md, section 4.5.

How `start_run` gets what it needs. The signature has no room for the database, the model
client, the sandbox or the code author, and it must not change. So the application builds
one `Engine` with all of them at startup and hands it to `install_engine`; `start_run`
uses the installed engine. B-16 builds the real engine from the settings; a test builds
one with the scripted LLM and the fake sandbox.

A run of `single-oneshot`, step by step (proposal section 6):

1. Check that no scoring module is loaded in this process (`scoring_guard`). If one is,
   nothing is written.
2. Store the task as an artifact and write `task_submitted`. The run is in `coding`.
3. Hand the code author the task as agents see it (`TaskView`: no held-back checks, no
   IDs) and a model call bound to the run's gateway. Store the code as an artifact linked
   to its LLM call, and write `revision_created` with the ledger's running total.
4. Load the code in the sandbox with no test, store the report and write `load_checked`.
5. Move to `ready_for_review` and write `run_ready_for_review`. A product run waits there
   for a human; a benchmark run is over.

Instead of step 3 the run can end: output still malformed after the repair call writes
`run_failed`, and the token cap writes `run_budget_exhausted` with the last complete
revision. Steps 3 to 5 are one step of the state table, from `coding` to
`ready_for_review`. Every step checks its change of state with `next_state` before it
writes any of its events, so a step the state table forbids raises `ForbiddenTransition`
and writes nothing.

An error of the provider or of the sandbox (an outage, a rejected key, a Docker failure)
is not a result of the run and writes no event. The run is left without a final event,
which makes it interrupted. The caller gets `RunInterruptedError`, which names the run;
the original error is its cause. Resume (B-25) and the sweep runner (B-18) deal with such
runs. An error before `task_submitted` leaves no run behind and goes on as it is.

IDs of a run (`EventIds`) and the key of its call log (`RunKey`):

- Product run (`start_run`): project "default" until projects arrive with B-26, and a new
  ID for the task, the attempt and the run.
- Benchmark run outside a sweep (`run_public_task`, for `devteam run --task`): project
  "benchmark", the MBPP task ID as text ("17"), and a new ID for the attempt and the run.
- A run outside a sweep is logged as a sweep of its own, named by its run id, with
  repetition 1. So a stored answer is reused only when this same run is resumed, never by
  another run of the same task or by a retry.
- Benchmark run inside a sweep (`run_in_sweep`, for the sweep runner of B-18): the sweep
  runner names the sweep, the repetition and the start number. The run key is the sweep,
  the MBPP task ID as text, the variant, the repetition and, from the second start on, the
  start number; the project is the sweep; attempt and run get a new ID. `task_submitted`
  records the same, so the run can be matched to its entry in the sweep manifest from the
  event log alone.

Starting a run of a sweep again with the same key makes a new run (a new run id) on the
same call log: every step that already has a response is answered from the log, and only
the first step without one goes to the provider. The earlier run stays in the log as it
was; which run of a manifest entry counts is a rule of the protocol (docs/protocol.md,
section 10). This reuse holds while no prompt is built from a sandbox report, as in
`single-oneshot`: the new run executes its code again, and a report that differs would
change the next prompt (`ResumeMismatchError`). Runs of the loop (B-22) continue through
resume (B-25) instead.

A voided run (docs/protocol.md, section 10) must start fresh, without the answers of the
run it replaces. That is what the start number is for: the first start of a manifest entry
is `start=1`, and the sweep runner starts the entry again with `start=2`. The new key has
no answer in the call log, so every call goes to the provider and the ledger of the new
run begins at zero. The tokens of the voided run stay in the log under the first start,
with the same sweep id. A first start stores no start number, neither in the call log nor
in `task_submitted`: it stores what it stored before the number existed, and only a later
start is marked. Which run of an entry counts is a rule of the protocol (section 10): the
highest start number is taken over all runs of the entry, with or without a final event,
and only a run with that start number and a final event counts. Once an entry is started
again with the next start number, no run with a lower start number counts, not even one
that reached a final event. The sweep runner (B-18) cannot close the sweep until every
entry has a run that counts.

Resume (B-25) builds a new gateway with the same run key and asks the run's calls again
from the first one. That works because no prompt depends on an ID, a time or anything else
that is not stored: the code author sees only the task view, which can be built again from
the stored task.

Requirements (docs/requirements.md): F7, F9, F12, F13, F15, N4.
"""

import sqlite3
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from devteam.domain.events import (
    EventIds,
    LoadChecked,
    RevisionCreated,
    RunBudgetExhausted,
    RunEvent,
    RunFailed,
    RunReadyForReview,
    TaskSubmitted,
)
from devteam.domain.models import CodeRevision, PublicTask, TaskSpec, TaskView
from devteam.llm.budget import BudgetExhaustedError
from devteam.llm.call_log import CallLog, RunKey
from devteam.llm.client import LLMRequest, LLMResponse
from devteam.llm.gateway import CountingClient, Gateway
from devteam.orchestrator.configs import VariantConfig, get_variant
from devteam.orchestrator.roles import CodeAuthor, MalformedOutputError
from devteam.orchestrator.scoring_guard import check_no_scoring_module_loaded
from devteam.orchestrator.state_machine import Mode, State, Trigger, initial_state, next_state
from devteam.sandbox.base import Sandbox, SandboxLimits
from devteam.storage.artifacts import ArtifactStore
from devteam.storage.db import connect, migrate
from devteam.storage.event_log import EventLog

# Until B-26 adds projects, every product task belongs to this one project.
PRODUCT_PROJECT_ID = "default"
# The project of benchmark runs outside a sweep. Inside a sweep, the sweep is the project.
BENCHMARK_PROJECT_ID = "benchmark"


class EngineNotInstalledError(RuntimeError):
    """`start_run` was called before the application installed an engine."""


class RunInterruptedError(RuntimeError):
    """A run stopped on an error that is not one of its results.

    The run is in the log without a final event, so it is interrupted and can be resumed.
    `run_id` names it; the original error is the cause (`__cause__`).
    """

    def __init__(self, run_id: str) -> None:
        super().__init__(f"run {run_id} stopped without a final event and can be resumed")
        self.run_id = run_id

    def __reduce__(self) -> tuple:
        """Keep the run id when the error is copied or sent to another process."""
        return type(self), (self.run_id,)


class _ActiveRun:
    """A run while the engine drives it: its IDs, its state and where it writes."""

    def __init__(
        self,
        ids: EventIds,
        variant: VariantConfig,
        mode: Mode,
        events: EventLog,
        artifacts: ArtifactStore,
    ) -> None:
        """Start in the first state of `variant`, with no revision yet."""
        self.ids = ids
        self.variant = variant
        self.mode = mode
        self.events = events
        self.artifacts = artifacts
        self.state: State = initial_state(variant)
        self.last_revision: int | None = None  # the number of the last complete revision

    def write(self, event_type: type[RunEvent], **fields: Any) -> None:
        """Append one event of this run to the log. The event checks its content first."""
        event = event_type(ids=self.ids, **fields)
        self.events.append(**event.log_arguments())

    def check(self, trigger: Trigger) -> State:
        """Return the state after `trigger`. Raises `ForbiddenTransition` if it is not allowed."""
        return next_state(self.state, trigger, variant=self.variant, mode=self.mode)

    def move(self, trigger: Trigger, event_type: type[RunEvent], **fields: Any) -> None:
        """Take the transition `trigger` and write the event that records it.

        The transition is checked first, so a forbidden one raises and writes nothing.
        """
        target = self.check(trigger)
        self.write(event_type, **fields)
        self.state = target


class Engine:
    """Runs variants on tasks. Built once, with everything a run needs."""

    def __init__(
        self,
        *,
        database: Path,
        client: CountingClient,
        call_parameters: Mapping[str, Any],
        token_cap: int,
        sandbox: Sandbox,
        sandbox_limits: SandboxLimits,
        code_author: CodeAuthor,
    ) -> None:
        """Keep the parts that every run uses.

        `database` is the SQLite file of the event log, the artifacts and the call log; its
        folder must exist. `call_parameters` is what `client` makes every call with (an
        adapter's `call_parameters`); the call log stores it. `token_cap` is the budget of
        each run, the same for every variant; the engine adds it to the parameters.
        """
        if "token_cap" in call_parameters:
            raise ValueError("call_parameters may not hold token_cap: the engine adds it")
        self._database = database
        self._client = client
        self._call_parameters = dict(call_parameters)
        self._token_cap = token_cap
        self._sandbox = sandbox
        self._sandbox_limits = sandbox_limits
        self._code_author = code_author

    def start_run(self, spec: TaskSpec, variant: str = "single-oneshot") -> str:
        """Run `variant` on a user's task in product mode and return the run id.

        Raises what the module function `start_run` raises, except `EngineNotInstalledError`.
        """
        return self._run(
            task=spec,
            view=TaskView.from_spec(spec),
            variant_name=variant,
            mode=Mode.PRODUCT,
            project_id=PRODUCT_PROJECT_ID,
            task_id=_new_id(),
        )

    def run_public_task(self, task: PublicTask, variant: str = "single-oneshot") -> str:
        """Run `variant` on a benchmark task in benchmark mode, outside a sweep.

        Raises what `start_run` raises, and returns the run id.
        """
        return self._run(
            task=task,
            view=TaskView.from_public_task(task),
            variant_name=variant,
            mode=Mode.BENCHMARK,
            project_id=BENCHMARK_PROJECT_ID,
            task_id=str(task.task_id),
        )

    def run_in_sweep(
        self, task: PublicTask, *, sweep_id: str, variant: str, repetition: int, start: int = 1
    ) -> str:
        """Run `variant` on a benchmark task as one run of a sweep, and return the run id.

        The run key in the call log is (`sweep_id`, task ID, `variant`, `repetition`,
        `start`), and the sweep is the project of the run. Called again with the same key,
        it makes a new run whose steps are answered from the call log as far as they have
        a response, so no provider call is repeated. Another repetition is another key:
        its calls go to the provider even if the prompts are the same.

        `start` is 1 for the first start of a manifest entry. To start a voided run again
        (docs/protocol.md, section 10), pass `start=2`: another key again, so the run
        reuses no answer of the voided run and its token count begins at zero. Start 1 is
        stored as no start number; `task_submitted.start` is set from 2 on.

        Raises what `start_run` raises. A blank `sweep_id`, the project name of runs outside
        a sweep ("default", "benchmark"), or a `repetition` or `start` that is not a
        positive int is a `ValueError`, and nothing is written.
        """
        return self._run(
            task=task,
            view=TaskView.from_public_task(task),
            variant_name=variant,
            mode=Mode.BENCHMARK,
            project_id=sweep_id,  # inside a sweep, the sweep is the project
            task_id=str(task.task_id),
            sweep_id=sweep_id,
            repetition=repetition,
            start=start,
        )

    def _run(
        self,
        *,
        task: TaskSpec | PublicTask,
        view: TaskView,
        variant_name: str,
        mode: Mode,
        project_id: str,
        task_id: str,
        sweep_id: str | None = None,
        repetition: int | None = None,
        start: int | None = None,
    ) -> str:
        """Drive one run until it waits for review or ends, and return its run id.

        `sweep_id`, `repetition` and `start` are given for a run of a sweep only. Nothing is
        written if a scoring module is loaded, the variant cannot run yet or an ID does not fit.
        An error after `task_submitted` is raised as `RunInterruptedError`.
        """
        check_no_scoring_module_loaded()
        variant = get_variant(variant_name)
        if variant.iterative:
            raise NotImplementedError(
                f"{variant.name} needs the loop, which arrives with B-22; "
                "only single-oneshot runs in v0.1"
            )
        ids = EventIds(
            project_id=project_id, task_id=task_id, attempt_id=_new_id(), run_id=_new_id()
        )
        key, sweep_fields = _run_key(ids, variant.name, sweep_id, repetition, start)
        conn = connect(self._database)
        try:
            migrate(conn)
            run = _ActiveRun(ids, variant, mode, EventLog(conn), ArtifactStore(conn))
            # Built before the first event, so that a setup error leaves no run behind.
            gateway = self._gateway(conn, key)
            task_hash = run.artifacts.put(task.model_dump_json())
            run.write(
                TaskSubmitted,
                task_hash=task_hash,
                variant=variant.name,
                mode=mode.value,
                **sweep_fields,
            )
            try:
                self._write_first_revision(run, view, gateway)
            except Exception as error:
                # The run is in the log now: tell the caller which run is interrupted.
                raise RunInterruptedError(ids.run_id) from error
        finally:
            conn.close()
        return ids.run_id

    def _gateway(self, conn: sqlite3.Connection, key: RunKey) -> Gateway:
        """Build the gateway of the run with call log key `key`. Nothing else builds one."""
        # The cap is a parameter of every call, so a run resumed with another cap is refused.
        parameters = {**self._call_parameters, "token_cap": self._token_cap}
        return Gateway(self._client, CallLog(conn, key, parameters), token_cap=self._token_cap)

    def _write_first_revision(self, run: _ActiveRun, view: TaskView, gateway: Gateway) -> None:
        """Steps 3 to 5 of `single-oneshot`: one revision, its load check, then review."""

        def call_model(request: LLMRequest) -> LLMResponse:
            # The run's cap is the response limit; the gateway lowers it to what is left.
            return gateway.complete(request, max_output_tokens=self._token_cap)

        try:
            revision = self._code_author.write_code(view, call_model)
        except MalformedOutputError:
            run.move(Trigger.OUTPUT_MALFORMED, RunFailed, reason="malformed_output")
            return
        except BudgetExhaustedError:
            run.move(
                Trigger.TOKEN_CAP_REACHED, RunBudgetExhausted, final_revision=run.last_revision
            )
            return
        number = 1  # single-oneshot writes one revision; the loop of B-22 counts them
        run.check(Trigger.FIRST_REVISION_WRITTEN)  # before any event of this step is written
        self._save_revision(run, gateway, number, revision)
        self._check_load(run, number, revision.code)
        run.move(Trigger.FIRST_REVISION_WRITTEN, RunReadyForReview, revision=number)

    def _save_revision(
        self, run: _ActiveRun, gateway: Gateway, number: int, revision: CodeRevision
    ) -> None:
        """Store a revision's code, linked to the call that wrote it, and record it."""
        call_id = gateway.last_call_id
        if call_id is None:
            raise RuntimeError("the code author returned a revision without a model call")
        code_hash = run.artifacts.put(revision.code, llm_call_id=call_id)
        # The ledger's running total when the revision is saved (B-14): with it, variants
        # can be compared at equal spend.
        run.write(
            RevisionCreated,
            revision=number,
            code_hash=code_hash,
            llm_call_id=call_id,
            tokens_used=gateway.ledger.total,
        )
        run.last_revision = number

    def _check_load(self, run: _ActiveRun, number: int, code: str) -> None:
        """Load a revision in the sandbox with no test, and record whether it loads."""
        report = self._sandbox.execute(code, [], self._sandbox_limits)
        report_hash = run.artifacts.put(report.model_dump_json())
        # The code loaded only if loading raised nothing and the execution ended normally:
        # code that runs out of time or memory while it loads has no load error either.
        loaded = report.load_error is None and report.end_reason == "completed"
        run.write(LoadChecked, revision=number, report_hash=report_hash, loaded=loaded)


def _new_id() -> str:
    """Return a new ID for a task, an attempt or a run."""
    return uuid.uuid4().hex


def _run_key(
    ids: EventIds, variant: str, sweep_id: str | None, repetition: int | None, start: int | None
) -> tuple[RunKey, dict[str, Any]]:
    """Return the call log key of a run and the sweep fields of its `task_submitted`.

    Outside a sweep (`sweep_id` None) a run is a sweep of its own, named by its run id,
    with repetition 1 and no start number, and `task_submitted` gets no sweep fields.
    Inside a sweep, start 1 is stored as no start number (None).
    """
    if sweep_id is None:
        key = RunKey(sweep_id=ids.run_id, task_id=ids.task_id, variant=variant, repetition=1)
        return key, {}
    # The sweep is the project of its runs; it must not share one with runs outside a sweep.
    if sweep_id in (PRODUCT_PROJECT_ID, BENCHMARK_PROJECT_ID):
        raise ValueError(f"{sweep_id!r} is the project of runs outside a sweep, not a sweep id")
    # Checked here, before anything is written: RunKey would turn True into 1 and "2" into 2.
    for name, value in (("repetition", repetition), ("start", start)):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive int, got {value!r}")
    sweep_fields = {
        "sweep_id": sweep_id,
        "repetition": repetition,
        "start": None if start == 1 else start,
    }
    return RunKey(task_id=ids.task_id, variant=variant, **sweep_fields), sweep_fields


# The engine `start_run` uses. Set once at startup with `install_engine`.
_installed: Engine | None = None


def install_engine(engine: Engine | None) -> None:
    """Make `engine` the one `start_run` uses; None removes it.

    The application calls this once at startup, with the engine it built from the
    settings (B-16). A test installs an engine with the scripted LLM and the fake sandbox.
    """
    global _installed
    _installed = engine


def start_run(spec: TaskSpec, variant: str = "single-oneshot") -> str:
    """Start a run of `variant` on the task `spec` and return its run id.

    The run is driven until it waits for review or ends. These errors write no run:
    `EngineNotInstalledError` if no engine is installed, `ValueError` for an unknown
    variant, `NotImplementedError` for a variant that needs the loop (B-22), and
    `ScoringModuleLoadedError` if a scoring module is loaded in this process. Raises
    `RunInterruptedError` if the run stopped on an error that is not one of its results,
    such as a provider or sandbox failure: the run is in the log without a final event.
    """
    if _installed is None:
        raise EngineNotInstalledError(
            "no engine is installed: the application builds one at startup and passes it "
            "to install_engine"
        )
    return _installed.start_run(spec, variant)
