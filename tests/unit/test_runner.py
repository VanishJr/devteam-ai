"""Tests of the sweep runner, `devteam eval` (backlog B-18).

The model is a thread-safe stand-in written here and the sandbox only "loads" code: no
network, no Docker, no code is run. The code author is a stub that sends the task text as
its only prompt part, with no prompt template. The settings come from
environment variables set here; the `.env` file of the repository is not read. The frozen
lists are made-up task IDs in a folder of the test: no test reads or writes `splits/` of
the repository.
"""

import hashlib
import json
import math
import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from devteam import demo
from devteam.agents.templates import PLACEHOLDERS, PromptTemplates
from devteam.benchmark import public
from devteam.config import Settings
from devteam.domain.events import TaskSubmitted, read_event
from devteam.domain.models import (
    CodeRevision,
    ExecutionReport,
    FunctionSignature,
    PublicTask,
    TaskView,
)
from devteam.evaluation import manifest as manifest_module
from devteam.evaluation import runner
from devteam.evaluation.manifest import (
    CLOSED_FILE,
    INTERRUPTED_FILE,
    MANIFEST_FILE,
    SweepClosure,
    SweepFileError,
    SweepManifest,
    entry_key,
    entry_order,
    load_closure,
    load_interruptions,
    load_manifest,
    sweep_folder,
)
from devteam.llm.client import LLMRequest, LLMResponse, RequestPart, TokenUsage
from devteam.llm.gateway import ProviderError, ProviderUnavailableError
from devteam.llm.pricing import cost_usd
from devteam.orchestrator.engine import Engine, RunInterruptedError
from devteam.orchestrator.launch import database_path
from devteam.orchestrator.roles import MalformedOutputError, ModelCall
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.docker_runner import SandboxUnavailable
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

pytestmark = pytest.mark.usefixtures("run_process")

PARAMETERS = {"provider": "scripted", "model": "scripted-llm", "effort": "medium"}
TOKEN_CAP = 30_000  # the default of the settings, which the manifest records
LISTS = {"dev": [11, 12, 13], "heldout_100": [21], "extension": [31]}
CODE = CodeRevision(code="def f():\n    return 1\n").model_dump_json()
SECRET = "never-quote-this-text"


class SweepLLM:
    """Answers every code call with the same code, from any thread, and counts the calls.

    `before_call` runs at the start of every call, in the calling thread.
    """

    def __init__(self, before_call: Callable[[LLMRequest], None] | None = None) -> None:
        """Start with no call."""
        self.before_call = before_call
        self.calls: list[str] = []  # the task text of each call, in order
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def count_input_tokens(self, request: LLMRequest) -> int:
        """Count one token per four characters of the prompt, rounded up."""
        return math.ceil(sum(len(part.text) for part in request.parts) / 4)

    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse:
        """Record the call and answer with `CODE`."""
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls.append(request.parts[0].text)
        try:
            if self.before_call is not None:
                self.before_call(request)
            usage = TokenUsage(input_tokens=300, output_tokens=100)
            return LLMResponse(text=CODE, usage=usage, model_id="scripted-llm", stop="end")
        finally:
            with self._lock:
                self.active -= 1


class LoadingSandbox:
    """Says that every code loads, from any thread. The calls in `fail_calls` raise `error`."""

    def __init__(self, fail_calls: Sequence[int] = (), error: Exception | None = None) -> None:
        """`fail_calls` are numbers of calls, from 1. By default they fail like a bug."""
        self.fail_calls = set(fail_calls)
        self.error = error or RuntimeError("a bug in the test sandbox")
        self.count = 0
        self._lock = threading.Lock()

    def execute(self, code: str, tests: Sequence, limits: SandboxLimits) -> ExecutionReport:
        """Return a report of a load with no test, or raise for a failing call."""
        with self._lock:
            self.count += 1
            number = self.count
        if number in self.fail_calls:
            raise self.error
        return ExecutionReport(
            load_error=None, results=[], end_reason="completed", duration_s=0.1, image="fake"
        )


class StubAuthor:
    """Stand-in for the single agent: the task text is the prompt, the answer is parsed."""

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Ask the model once and parse its answer; no repair call."""
        request = LLMRequest(
            role="single",
            call_kind="code",
            prompt_version="test-stub",
            parts=[RequestPart(origin="task_field", text=task.text)],
            output_schema=CodeRevision.model_json_schema(),
        )
        try:
            return CodeRevision.model_validate_json(call_model(request).text)
        except ValidationError as error:
            raise MalformedOutputError(str(error)) from error


class Folders(SimpleNamespace):
    """The folders a test runs in."""

    state: Path
    public: Path
    splits: Path


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Folders:
    """Settings from the environment only, public records and made-up frozen lists.

    Every DEVTEAM_ variable and provider key of the shell is removed first. One run at a
    time, so that the order of the calls is the order of the manifest.
    """
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for name in list(os.environ):
        if name.startswith("DEVTEAM_") or name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name)
    found = Folders(state=tmp_path / "var", public=tmp_path / "public", splits=tmp_path / "s")
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(found.state))
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(found.public))
    monkeypatch.setenv("DEVTEAM_SWEEP_CONCURRENCY", "1")
    found.public.mkdir()
    found.splits.mkdir()
    monkeypatch.setattr(public, "SPLITS_DIR", found.splits)
    for name, task_ids in LISTS.items():
        (found.splits / f"{name}.txt").write_text(
            "".join(f"{task_id}\n" for task_id in task_ids), encoding="utf-8"
        )
        for task_id in task_ids:
            task = PublicTask(
                task_id=task_id,
                text=f"Task {task_id}: write f.",
                signature=FunctionSignature(name="f", parameters=[]),
            )
            (found.public / f"{task_id}.json").write_text(task.model_dump_json(), "utf-8")
    return found


def make_engine(llm: SweepLLM, sandbox: LoadingSandbox | None = None) -> Engine:
    """Build an engine on the database of the settings, as `build_engine` would."""
    database = database_path(Settings())
    database.parent.mkdir(parents=True, exist_ok=True)
    return Engine(
        database=database,
        client=llm,
        call_parameters=PARAMETERS,
        token_cap=TOKEN_CAP,
        sandbox=sandbox or LoadingSandbox(),
        sandbox_limits=SandboxLimits(timeout_s=5),
        code_author=StubAuthor(),
    )


def start(llm: SweepLLM, sandbox: LoadingSandbox | None = None, **options) -> int:
    """Start a new sweep over the dev list, one variant, two repetitions, unless told else."""
    arguments = {"task_list": "dev", "variants": ["single-oneshot"], "repetitions": 2, "seed": 7}
    return runner.eval_command(engine=make_engine(llm, sandbox), **(arguments | options))


def resume(llm: SweepLLM, sweep_id: str, sandbox: LoadingSandbox | None = None) -> int:
    """Continue a sweep."""
    return runner.eval_command(engine=make_engine(llm, sandbox), resume=sweep_id)


def the_sweep(folders: Folders) -> str:
    """Return the id of the only sweep in the state folder."""
    (folder,) = (folders.state / "sweeps").iterdir()
    return folder.name


def events(folders: Folders) -> list:
    """Every event of the log, as stored."""
    with closing(connect(database_path(Settings()))) as conn:
        return EventLog(conn).read_all()


def runs_of(folders: Folders, sweep_id: str) -> dict[tuple[int, str, int], list[str]]:
    """The run ids of each entry of the sweep, from its task_submitted events."""
    found: dict[tuple[int, str, int], list[str]] = {}
    for event in events(folders):
        if event.event_type == "task_submitted":
            start_event = read_event(event)
            assert isinstance(start_event, TaskSubmitted)
            if start_event.sweep_id == sweep_id:
                key = (int(event.task_id), start_event.variant, start_event.repetition)
                found.setdefault(key, []).append(event.run_id)
    return found


# --- B-18: runs the chosen variants over a task list for a number of repetitions ---


def test_every_entry_of_the_manifest_runs_once(folders: Folders) -> None:
    llm = SweepLLM()

    exit_code = start(llm)

    sweep_id = the_sweep(folders)
    manifest = load_manifest(folders.state, sweep_id)
    assert exit_code == 0
    assert [entry_key(entry) for entry in manifest.entries] == [
        (task_id, "single-oneshot", repetition) for repetition in (1, 2) for task_id in LISTS["dev"]
    ]
    assert {key: len(run_ids) for key, run_ids in runs_of(folders, sweep_id).items()} == {
        entry_key(entry): 1 for entry in manifest.entries
    }
    assert len(llm.calls) == len(manifest.entries) == 6


def test_the_runs_start_in_the_order_of_the_manifest(folders: Folders) -> None:
    llm = SweepLLM()

    start(llm)

    manifest = load_manifest(folders.state, the_sweep(folders))
    assert llm.calls == [f"Task {entry.task_id}: write f." for entry in manifest.entries]


# --- B-21: `--limit` takes the first tasks of the dev list ---


def test_a_limit_runs_only_the_first_tasks_of_the_dev_list(folders: Folders) -> None:
    llm = SweepLLM()

    exit_code = start(llm, limit=2, repetitions=1)

    manifest = load_manifest(folders.state, the_sweep(folders))
    first = LISTS["dev"][:2]
    assert exit_code == 0
    assert (manifest.task_list, manifest.task_ids) == ("dev", first)
    assert llm.calls == [f"Task {task_id}: write f." for task_id in first]
    assert load_closure(folders.state, manifest.sweep_id) is not None


def test_the_demo_command_finds_the_sweep_in_the_first_line(folders: Folders, capsys) -> None:
    start(SweepLLM(), limit=1, repetitions=1)

    found = demo.SWEEP_ID.search(capsys.readouterr().out.splitlines()[0])
    assert found is not None
    assert found.group() == the_sweep(folders)


def test_a_limit_lowers_the_cost_bound(folders: Folders) -> None:
    start(SweepLLM(), limit=1, repetitions=1)

    manifest = load_manifest(folders.state, the_sweep(folders))
    one_run = cost_usd(manifest.model, input_tokens=0, output_tokens=manifest.token_cap)
    assert manifest.cost_bound_usd == str(one_run)


@pytest.mark.parametrize("task_list", ["heldout_100", "extension"])
@pytest.mark.parametrize("official", [False, True])
def test_an_official_list_takes_no_limit(
    folders: Folders, task_list: str, official: bool, capsys
) -> None:
    llm = SweepLLM()

    exit_code = start(llm, task_list=task_list, official=official, limit=1)

    assert exit_code == 1
    assert capsys.readouterr().err != ""
    assert not (folders.state / "sweeps").exists()
    assert llm.calls == []


def test_the_refusal_of_a_limit_on_an_official_list_says_why(folders: Folders, capsys) -> None:
    start(SweepLLM(), task_list="heldout_100", official=True, limit=1)

    assert "--limit is for the dev list" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("limit", "message"),
    [
        (0, "--limit must be 1 or more"),
        (True, "--limit must be 1 or more"),
        (len(LISTS["dev"]) + 1, "is more than the"),
    ],
)
def test_a_limit_that_does_not_fit_the_list_is_refused(
    folders: Folders, limit: int, message: str, capsys
) -> None:
    exit_code = start(SweepLLM(), limit=limit)

    assert exit_code == 1
    assert message in capsys.readouterr().err
    assert not (folders.state / "sweeps").exists()


def test_a_resumed_sweep_takes_no_limit(folders: Folders, capsys) -> None:
    start(SweepLLM(), limit=2)

    exit_code = runner.eval_command(resume=the_sweep(folders), limit=1)

    assert exit_code == 1
    assert "--resume takes no other option" in capsys.readouterr().err


# --- B-18: before the first call it writes a manifest of the official runs ---


def test_the_manifest_is_written_before_the_first_call(folders: Folders) -> None:
    seen: list[bool] = []
    llm = SweepLLM(lambda request: seen.append(bool(list(folders.state.glob("sweeps/*/*.json")))))

    start(llm)

    manifest = load_manifest(folders.state, the_sweep(folders))
    assert seen and all(seen)
    assert (manifest.task_list, manifest.task_ids, manifest.variants) == (
        "dev",
        LISTS["dev"],
        ["single-oneshot"],
    )
    assert (manifest.repetitions, manifest.seed, manifest.token_cap) == (2, 7, TOKEN_CAP)
    assert (manifest.model, manifest.effort, manifest.concurrency) == (
        "claude-haiku-5-5",
        "medium",
        1,
    )


def test_the_manifest_file_has_unix_line_ends_and_loads_back(folders: Folders) -> None:
    start(SweepLLM())

    sweep_id = the_sweep(folders)
    raw = (sweep_folder(folders.state, sweep_id) / MANIFEST_FILE).read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")
    assert SweepManifest.model_validate_json(raw) == load_manifest(folders.state, sweep_id)


def test_a_damaged_manifest_is_refused_without_quoting_it(folders: Folders, capsys) -> None:
    start(SweepLLM())
    sweep_id = the_sweep(folders)
    path = sweep_folder(folders.state, sweep_id) / MANIFEST_FILE
    path.write_text(json.dumps({"sweep_id": SECRET}), encoding="utf-8")
    capsys.readouterr()

    exit_code = resume(SweepLLM(), sweep_id)

    message = capsys.readouterr().err
    assert exit_code == 1
    assert "manifest.json" in message and "damaged" in message
    assert SECRET not in message


@pytest.mark.parametrize(
    "change",
    [
        lambda entries: entries[:-1],  # an entry is missing
        lambda entries: [*entries, entries[0]],  # an entry is there twice
        lambda entries: list(reversed(entries)),  # repetition 2 before repetition 1
    ],
)
def test_a_manifest_without_every_run_once_in_order_is_refused(folders: Folders, change) -> None:
    start(SweepLLM())
    fields = load_manifest(folders.state, the_sweep(folders)).model_dump()

    with pytest.raises(ValidationError, match="every run once"):
        SweepManifest(**(fields | {"entries": change(fields["entries"])}))


# --- B-18: refuses to start if runs x token cap x output price exceeds the USD cap ---


def test_a_sweep_over_the_usd_cap_is_refused_and_writes_nothing(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    # 6 runs x 30,000 tokens x USD 0.50 per million output tokens of Haiku 5.5 = USD 0.09.
    monkeypatch.setenv("DEVTEAM_MAX_SWEEP_USD", "0.08")

    exit_code = runner.eval_command(
        task_list="dev", variants=["single-oneshot"], repetitions=2, seed=7
    )

    message = capsys.readouterr().err
    assert exit_code == 1
    assert "USD 0.09" in message and "DEVTEAM_MAX_SWEEP_USD = 0.08" in message
    assert not folders.state.exists()  # no manifest, no database: nothing was written


def test_the_cost_bound_comes_from_the_price_table(
    folders: Folders, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVTEAM_MAX_SWEEP_USD", "0.09")  # exactly the bound: allowed

    exit_code = start(SweepLLM())

    manifest = load_manifest(folders.state, the_sweep(folders))
    assert exit_code == 0
    assert manifest.cost_bound_usd == str(cost_usd("claude-haiku-5-5", 0, 6 * TOKEN_CAP))
    assert manifest.max_sweep_usd == "0.09"


def test_a_model_without_a_price_is_refused(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("DEVTEAM_MODEL", "no-such-model")

    exit_code = runner.eval_command(
        task_list="dev", variants=["single-oneshot"], repetitions=1, seed=7
    )

    assert exit_code == 1
    assert "no price for model 'no-such-model'" in capsys.readouterr().err
    assert not folders.state.exists()


# --- B-18: runs execute at a fixed concurrency, variants interleaved in a seeded order ---


def test_the_order_follows_the_seed() -> None:
    variants = ["single-oneshot", "single-iter", "team-notester", "team-noplanner", "team"]

    first = entry_order([5, 6], variants, 2, seed=1)

    assert first == entry_order([5, 6], variants, 2, seed=1)
    assert first != entry_order([5, 6], variants, 2, seed=2)
    # Repetition by repetition, task by task, every variant once in each group.
    groups = [first[index : index + 5] for index in range(0, len(first), 5)]
    assert [(group[0].repetition, group[0].task_id) for group in groups] == [
        (1, 5),
        (1, 6),
        (2, 5),
        (2, 6),
    ]
    for group in groups:
        assert sorted(entry.variant for entry in group) == sorted(variants)
        assert len({(entry.task_id, entry.repetition) for entry in group}) == 1
    assert len({tuple(entry.variant for entry in group) for group in groups}) > 1


def test_runs_never_exceed_the_concurrency(
    folders: Folders, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVTEAM_SWEEP_CONCURRENCY", "2")
    # The first two calls wait for each other: with one run at a time they could not meet.
    meeting = threading.Barrier(2, timeout=10)
    llm = SweepLLM(lambda request: meeting.wait() if len(llm.calls) <= 2 else None)

    exit_code = start(llm)

    assert exit_code == 0
    assert llm.max_active == 2
    assert load_manifest(folders.state, the_sweep(folders)).concurrency == 2


def test_a_resumed_sweep_keeps_the_concurrency_of_its_manifest(
    folders: Folders, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[1]))
    monkeypatch.setenv("DEVTEAM_SWEEP_CONCURRENCY", "4")
    llm = SweepLLM(lambda request: time.sleep(0.05))  # long enough for calls to overlap

    resume(llm, the_sweep(folders))

    assert llm.max_active == 1


# --- B-18: a restarted sweep continues without repeating a completed call ---


def test_a_failed_run_stops_the_sweep_and_leaves_it_open(folders: Folders, capsys) -> None:
    llm = SweepLLM()

    exit_code = start(llm, LoadingSandbox(fail_calls=[2]))  # the load check of the 2nd run

    sweep_id = the_sweep(folders)
    message = capsys.readouterr().err
    assert exit_code == 1
    assert "task 12, single-oneshot, repetition 1" in message
    assert "RuntimeError: a bug in the test sandbox" in message
    assert message.count("a setup problem or a bug") == 1  # reported once
    assert f"devteam eval --resume {sweep_id}" in message
    assert len(llm.calls) == 2  # no run started after the failure
    assert load_closure(folders.state, sweep_id) is None
    assert not (sweep_folder(folders.state, sweep_id) / runner.LOCK_FILE).exists()


def test_a_run_that_could_not_start_stops_the_sweep_too(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    llm = SweepLLM()
    engine = make_engine(llm)
    real_run = engine.run_in_sweep

    def broken_for_task_12(task: PublicTask, **fields) -> str:
        if task.task_id == 12:
            raise OSError("no space left")  # nothing is in the event log yet
        return real_run(task, **fields)

    monkeypatch.setattr(engine, "run_in_sweep", broken_for_task_12)

    exit_code = runner.eval_command(
        task_list="dev", variants=["single-oneshot"], repetitions=2, seed=7, engine=engine
    )

    assert exit_code == 1
    assert "the run did not start: OSError: no space left" in capsys.readouterr().err
    assert llm.calls == ["Task 11: write f."]  # nothing after task 12


def test_an_error_with_half_a_character_is_recorded_with_its_cause(folders: Folders) -> None:
    gone = SandboxUnavailable("the daemon said \udc80")

    exit_code = start(SweepLLM(), LoadingSandbox(fail_calls=[1], error=gone))

    (record,) = load_interruptions(folders.state, the_sweep(folders))
    assert exit_code == 1
    assert record.cause == "docker_failure"
    assert record.error == "SandboxUnavailable: the daemon said \\udc80"


def test_a_resumed_sweep_makes_no_second_call_for_a_finished_step(folders: Folders) -> None:
    first = SweepLLM()
    start(first, LoadingSandbox(fail_calls=[2]))
    sweep_id = the_sweep(folders)
    second = SweepLLM()

    exit_code = resume(second, sweep_id)

    manifest = load_manifest(folders.state, sweep_id)
    assert exit_code == 0
    # The interrupted run of task 12 had its answer logged: the new run reuses it.
    assert len(first.calls) + len(second.calls) == len(manifest.entries)
    assert second.calls == [f"Task {entry.task_id}: write f." for entry in manifest.entries[2:]]
    interrupted, counted = runs_of(folders, sweep_id)[(12, "single-oneshot", 1)]
    closure = load_closure(folders.state, sweep_id)
    assert closure is not None
    assert interrupted not in {run.run_id for run in closure.runs}
    assert counted in {run.run_id for run in closure.runs}
    (record,) = load_interruptions(folders.state, sweep_id)
    assert (record.run_id, record.cause, record.voided) == (interrupted, "other", False)


# --- Infrastructure failures void a run (protocol, section 10; notes in issue #18) ---


@pytest.mark.parametrize("cause", ["docker_failure", "provider_outage"])
def test_an_infrastructure_failure_voids_the_run_and_stops_the_sweep(
    folders: Folders, cause: str, capsys
) -> None:
    llm = SweepLLM()
    sandbox = LoadingSandbox()
    if cause == "docker_failure":  # the load check of the second run
        sandbox = LoadingSandbox(fail_calls=[2], error=SandboxUnavailable("the daemon is gone"))
    else:  # the model call of the second run, after the gateway's retries

        def outage(request: LLMRequest) -> None:
            if len(llm.calls) == 2:
                raise ProviderUnavailableError("the provider failed on every attempt")

        llm.before_call = outage

    exit_code = start(llm, sandbox)

    sweep_id = the_sweep(folders)
    (record,) = load_interruptions(folders.state, sweep_id)
    assert exit_code == 1
    assert (record.task_id, record.cause, record.voided) == (12, cause, True)
    assert "the run is voided" in capsys.readouterr().err
    assert len(llm.calls) == 2  # no run started after the failure


def submitted(folders: Folders, task_id: int, repetition: int = 1) -> list[tuple[str, int | None]]:
    """The run id and stored start number of every run of one entry, oldest first."""
    return [
        (event.run_id, event.payload.get("start"))
        for event in events(folders)
        if event.event_type == "task_submitted"
        and event.task_id == str(task_id)
        and event.payload["repetition"] == repetition
    ]


DOCKER_GONE = SandboxUnavailable("the daemon is gone")


def test_a_voided_run_starts_again_fresh_with_start_number_2(folders: Folders) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2], error=DOCKER_GONE))
    sweep_id = the_sweep(folders)
    llm = SweepLLM()

    exit_code = resume(llm, sweep_id)

    (voided, first), (counted, second) = submitted(folders, 12)
    closure = load_closure(folders.state, sweep_id)
    assert exit_code == 0
    assert (first, second) == (None, 2)
    assert llm.calls[0] == "Task 12: write f."  # no answer of the voided run is reused
    named = {run.run_id for run in closure.runs}
    assert counted in named and voided not in named


def test_a_second_start_hit_again_is_continued_and_never_gets_start_3(folders: Folders) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2], error=DOCKER_GONE))
    sweep_id = the_sweep(folders)
    second = SweepLLM()
    resume(second, sweep_id, LoadingSandbox(fail_calls=[1], error=DOCKER_GONE))
    resume(SweepLLM(), sweep_id, LoadingSandbox(fail_calls=[1], error=DOCKER_GONE))
    last = SweepLLM()

    exit_code = resume(last, sweep_id)

    records = load_interruptions(folders.state, sweep_id)
    assert exit_code == 0
    assert [stored for _, stored in submitted(folders, 12)] == [None, 2, 2, 2]
    assert [(record.start, record.voided) for record in records] == [
        (1, True),
        (2, False),
        (2, False),
    ]
    assert second.calls == ["Task 12: write f."]
    # Start 2 goes on with its own answer: only the four entries after it call the model.
    assert last.calls == [f"Task {task_id}: write f." for task_id in (13, 11, 12, 13)]
    counted = {run.run_id for run in load_closure(folders.state, sweep_id).runs}
    assert submitted(folders, 12)[-1][0] in counted


def test_a_run_continued_after_a_fix_is_voided_by_a_later_infrastructure_failure(
    folders: Folders,
) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))  # a bug: the run keeps start 1
    sweep_id = the_sweep(folders)
    resume(SweepLLM(), sweep_id, LoadingSandbox(fail_calls=[1], error=DOCKER_GONE))

    exit_code = resume(SweepLLM(), sweep_id)

    assert exit_code == 0
    assert [stored for _, stored in submitted(folders, 12)] == [None, None, 2]


def test_an_entry_with_a_final_run_never_starts_again(folders: Folders) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[3], error=DOCKER_GONE))
    sweep_id = the_sweep(folders)

    resume(SweepLLM(), sweep_id)

    assert len(submitted(folders, 11)) == len(submitted(folders, 12)) == 1
    assert len(submitted(folders, 13)) == 2


def test_a_final_first_start_does_not_count_once_a_second_start_exists(folders: Folders) -> None:
    # The runner never makes this state: start 2 of a finished entry is begun by hand here.
    start(SweepLLM(), LoadingSandbox(fail_calls=[3]))  # the sweep stays open
    sweep_id = the_sweep(folders)
    task = PublicTask.model_validate_json((folders.public / "11.json").read_text("utf-8"))
    with pytest.raises(RunInterruptedError):
        make_engine(SweepLLM(), LoadingSandbox(fail_calls=[1])).run_in_sweep(
            task, sweep_id=sweep_id, variant="single-oneshot", repetition=1, start=2
        )

    exit_code = resume(SweepLLM(), sweep_id)

    runs = submitted(folders, 11)
    counted = {run.run_id for run in load_closure(folders.state, sweep_id).runs}
    assert exit_code == 0
    assert [stored for _, stored in runs] == [None, 2, 2]
    assert runs[2][0] in counted and runs[0][0] not in counted


def test_of_two_final_runs_with_one_start_number_the_first_counts(folders: Folders) -> None:
    # The runner never makes this state: the second run of task 11 is begun by hand here.
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))  # task 11 is final, the sweep stays open
    sweep_id = the_sweep(folders)
    task = PublicTask.model_validate_json((folders.public / "11.json").read_text("utf-8"))
    make_engine(SweepLLM()).run_in_sweep(
        task, sweep_id=sweep_id, variant="single-oneshot", repetition=1
    )

    resume(SweepLLM(), sweep_id)

    first, by_hand = (run_id for run_id, _ in submitted(folders, 11))
    counted = {run.run_id for run in load_closure(folders.state, sweep_id).runs}
    assert first in counted and by_hand not in counted


def test_a_start_number_above_2_in_the_log_is_refused(folders: Folders, capsys) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))
    sweep_id = the_sweep(folders)
    task = PublicTask.model_validate_json((folders.public / "12.json").read_text("utf-8"))
    with pytest.raises(RunInterruptedError):
        make_engine(SweepLLM(), LoadingSandbox(fail_calls=[1])).run_in_sweep(
            task, sweep_id=sweep_id, variant="single-oneshot", repetition=1, start=3
        )
    llm = SweepLLM()

    exit_code = resume(llm, sweep_id)

    assert exit_code == 1
    assert "has a run with start number 3" in capsys.readouterr().err
    assert llm.calls == []


def test_the_cost_guard_counts_a_second_budget_for_a_second_start(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("DEVTEAM_MAX_SWEEP_USD", "0.09")  # enough for the six first starts
    start(SweepLLM(), LoadingSandbox(fail_calls=[2], error=DOCKER_GONE))
    sweep_id = the_sweep(folders)
    llm = SweepLLM()

    refused = resume(llm, sweep_id)
    message = capsys.readouterr().err
    monkeypatch.setenv("DEVTEAM_MAX_SWEEP_USD", "0.105")  # exactly seven budgets
    exit_code = resume(SweepLLM(), sweep_id)

    assert refused == 1
    assert "could cost up to USD 0.105: 6 entries and 1 second starts" in message
    assert llm.calls == []
    assert exit_code == 0


def test_the_cost_guard_adds_up_the_second_starts_of_every_resume(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("DEVTEAM_MAX_SWEEP_USD", "0.105")  # one second start fits, two do not
    start(SweepLLM(), LoadingSandbox(fail_calls=[2], error=DOCKER_GONE))
    sweep_id = the_sweep(folders)
    # Start 2 of task 12 goes through; then task 13 is voided as well.
    resume(SweepLLM(), sweep_id, LoadingSandbox(fail_calls=[2], error=DOCKER_GONE))
    capsys.readouterr()
    llm = SweepLLM()

    exit_code = resume(llm, sweep_id)

    assert exit_code == 1
    assert "could cost up to USD 0.12: 6 entries and 2 second starts" in capsys.readouterr().err
    assert llm.calls == []


def test_a_resumed_sweep_keeps_to_a_usd_cap_that_was_lowered(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))
    monkeypatch.setenv("DEVTEAM_MAX_SWEEP_USD", "0.08")  # the six runs may cost 0.09
    llm = SweepLLM()

    exit_code = resume(llm, the_sweep(folders))

    assert exit_code == 1
    assert "more than the cap DEVTEAM_MAX_SWEEP_USD = 0.08" in capsys.readouterr().err
    assert llm.calls == []


def test_a_run_left_without_a_record_is_a_host_crash_and_starts_again(folders: Folders) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))
    sweep_id = the_sweep(folders)
    # As if the process had died before it could record why the run stopped.
    (sweep_folder(folders.state, sweep_id) / INTERRUPTED_FILE).unlink()

    exit_code = resume(SweepLLM(), sweep_id)

    (record,) = load_interruptions(folders.state, sweep_id)
    assert exit_code == 0
    assert (record.task_id, record.start, record.cause) == (12, 1, "host_crash")
    assert [stored for _, stored in submitted(folders, 12)] == [None, 2]


def test_a_run_left_after_a_fatal_call_is_no_host_crash(folders: Folders) -> None:
    def rejected(request: LLMRequest) -> None:
        if len(first.calls) == 2:
            raise ProviderError("the key was rejected")

    first = SweepLLM(rejected)
    start(first)
    sweep_id = the_sweep(folders)
    (sweep_folder(folders.state, sweep_id) / INTERRUPTED_FILE).unlink()

    exit_code = resume(SweepLLM(), sweep_id)

    (record,) = load_interruptions(folders.state, sweep_id)
    assert exit_code == 0
    assert (record.cause, record.voided) == ("other", False)
    assert [stored for _, stored in submitted(folders, 12)] == [None, None]


def test_an_interruption_that_cannot_be_recorded_does_not_hide_its_error(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def full_disk(*args) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(runner, "add_interruption", full_disk)

    exit_code = start(SweepLLM(), LoadingSandbox(fail_calls=[2], error=DOCKER_GONE))

    message = capsys.readouterr().err
    assert exit_code == 1
    assert "could not record the interrupted run: no space left" in message
    assert "SandboxUnavailable: the daemon is gone" in message


def test_the_command_names_every_entry_that_blocks_closing(folders: Folders, capsys) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))

    message = capsys.readouterr().err

    assert "5 of 6 entries have no run that counts" in message
    assert "single-oneshot, repetition 1: task 12, 13\n" in message
    assert "single-oneshot, repetition 2: task 11, 12, 13\n" in message


def test_docker_not_running_refuses_the_sweep_before_anything_is_written(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def no_docker(self) -> str:
        raise SandboxUnavailable("Docker is not running")

    def no_engine(settings):
        raise AssertionError("the engine is built only after the Docker check")

    monkeypatch.setattr(runner.DockerSandbox, "image_ref", no_docker)
    monkeypatch.setattr(runner, "build_engine", no_engine)

    exit_code = runner.eval_command(
        task_list="dev", variants=["single-oneshot"], repetitions=1, seed=7
    )

    assert exit_code == 1
    assert "Docker is not running" in capsys.readouterr().err
    assert not (folders.state / "sweeps").exists()


def test_ctrl_c_stops_the_sweep_and_leaves_it_open(
    folders: Folders, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_as_completed = runner.as_completed

    def stopped_after_one(futures) -> Iterator:
        iterator = real_as_completed(futures)
        yield next(iterator)
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "as_completed", stopped_after_one)
    llm = SweepLLM()

    exit_code = start(llm)

    sweep_id = the_sweep(folders)
    assert exit_code == runner.EXIT_STOPPED_BY_USER
    assert load_closure(folders.state, sweep_id) is None
    assert len(llm.calls) < 6
    assert not (sweep_folder(folders.state, sweep_id) / runner.LOCK_FILE).exists()


def test_a_second_ctrl_c_keeps_the_lock_until_the_running_calls_have_ended(
    folders: Folders, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, go_on = threading.Event(), threading.Event()

    def wait_in_the_call(request: LLMRequest) -> None:
        started.set()
        assert go_on.wait(10)

    def first_ctrl_c(futures) -> Iterator:
        assert started.wait(10)
        raise KeyboardInterrupt

    lock_held: list[bool] = []

    class SecondCtrlC(runner.ThreadPoolExecutor):
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            if not go_on.is_set():  # the first wait: the call is still going
                super().shutdown(wait=False, cancel_futures=cancel_futures)
                go_on.set()
                raise KeyboardInterrupt
            super().shutdown(wait=wait, cancel_futures=cancel_futures)
            lock = sweep_folder(folders.state, the_sweep(folders)) / runner.LOCK_FILE
            lock_held.append(lock.exists())

    monkeypatch.setattr(runner, "as_completed", first_ctrl_c)
    monkeypatch.setattr(runner, "ThreadPoolExecutor", SecondCtrlC)
    llm = SweepLLM(wait_in_the_call)

    exit_code = start(llm)

    assert exit_code == runner.EXIT_STOPPED_BY_USER
    assert lock_held == [True]
    assert llm.active == 0 and len(llm.calls) == 1
    # The run that was going has its result, so a later resume does not start it again.
    assert events(folders)[-1].event_type == "run_ready_for_review"


def test_a_run_that_fails_after_ctrl_c_is_reported(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    started = threading.Event()

    def ctrl_c(futures) -> Iterator:
        assert started.wait(10)
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "as_completed", ctrl_c)
    llm = SweepLLM(lambda request: started.set())

    exit_code = start(llm, LoadingSandbox(fail_calls=[1], error=DOCKER_GONE))

    message = capsys.readouterr().err
    assert exit_code == runner.EXIT_STOPPED_BY_USER
    assert "task 11, single-oneshot, repetition 1" in message
    assert "the run is voided" in message


def test_a_closed_output_pipe_stops_the_sweep_and_no_run_starts_later(
    folders: Folders, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As in `devteam eval ... | head`: writing a progress line fails in the main thread.
    monkeypatch.setattr(runner, "PROGRESS_EVERY", 1)
    pipe_closed = threading.Event()

    def closed_pipe(*values, **options) -> None:
        if "runs finished" in str(values[0]):
            pipe_closed.set()
            raise BrokenPipeError("the reader is gone")

    monkeypatch.setattr(runner, "print", closed_pipe, raising=False)

    def wait_after_the_first(request: LLMRequest) -> None:
        if len(llm.calls) > 1:  # these calls are going when the progress line fails
            assert pipe_closed.wait(10)

    llm = SweepLLM(wait_after_the_first)
    monkeypatch.setenv("DEVTEAM_SWEEP_CONCURRENCY", "2")

    exit_code = start(llm)

    calls_at_the_end = len(llm.calls)
    workers = [thread for thread in threading.enumerate() if "ThreadPoolExecutor" in thread.name]
    assert exit_code == 1
    assert workers == []  # nothing goes on without the lock
    assert calls_at_the_end < 6
    assert load_closure(folders.state, the_sweep(folders)) is None


@pytest.mark.parametrize(
    ("name", "value", "words"),
    [
        ("DEVTEAM_TOKEN_CAP_PER_RUN", "10000", "is 10000, the manifest has 30000"),
        ("DEVTEAM_MODEL", "claude-sonnet-5-5", "is 'claude-sonnet-5-5', the manifest has"),
        ("DEVTEAM_EFFORT", "low", "is 'low', the manifest has 'medium'"),
    ],
)
def test_a_resumed_sweep_refuses_settings_other_than_its_manifest(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys, name: str, value: str, words: str
) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[1]))
    monkeypatch.setenv("DEVTEAM_MAX_SWEEP_USD", "1000")  # so that the cost guard lets it pass
    monkeypatch.setenv(name, value)
    llm = SweepLLM()

    exit_code = resume(llm, the_sweep(folders))

    message = capsys.readouterr().err
    assert exit_code == 1
    assert f"{name} {words}" in message
    assert llm.calls == []


@pytest.mark.parametrize(("version", "expected"), [("test-stub", 0), ("v2", 1)])
def test_a_sweep_is_not_resumed_with_templates_of_another_version(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys, version: str, expected: int
) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))  # two calls with version "test-stub"
    llm = SweepLLM()
    texts = dict.fromkeys(PLACEHOLDERS, "${task}")
    monkeypatch.setattr(runner, "load_templates", lambda: PromptTemplates(version, texts))
    monkeypatch.setattr(runner, "build_engine", lambda settings: make_engine(llm))
    monkeypatch.setattr(runner.DockerSandbox, "image_ref", lambda self: "fake")

    exit_code = runner.eval_command(resume=the_sweep(folders))

    message = capsys.readouterr().err
    assert exit_code == expected
    if expected:
        assert "have version 'v2'" in message and "calls with 'test-stub'" in message
        assert llm.calls == []


def test_a_sweep_with_nothing_left_to_run_is_closed_whatever_cap_and_templates_say(
    folders: Folders, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Nothing is spent and no prompt is sent any more, so neither check may block closing.
    start(SweepLLM())
    sweep_id = the_sweep(folders)
    (sweep_folder(folders.state, sweep_id) / CLOSED_FILE).unlink()  # as if it died just before
    llm = SweepLLM()
    texts = dict.fromkeys(PLACEHOLDERS, "${task}")
    monkeypatch.setattr(runner, "load_templates", lambda: PromptTemplates("v2", texts))
    monkeypatch.setattr(runner, "build_engine", lambda settings: make_engine(llm))
    monkeypatch.setattr(runner.DockerSandbox, "image_ref", lambda self: "fake")
    monkeypatch.setenv("DEVTEAM_MAX_SWEEP_USD", "0.01")

    exit_code = runner.eval_command(resume=sweep_id)

    assert exit_code == 0
    assert load_closure(folders.state, sweep_id) is not None
    assert llm.calls == []


def test_a_per_role_model_is_refused(folders: Folders, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEVTEAM_MODEL_CODER", "claude-sonnet-5-5")
    llm = SweepLLM()

    exit_code = start(llm)

    assert exit_code == 1
    assert "one model for every role" in capsys.readouterr().err
    assert llm.calls == [] and not (folders.state / "sweeps").exists()


def test_resume_takes_no_other_option(folders: Folders, capsys) -> None:
    exit_code = runner.eval_command(resume="sweep-20261221T153000Z-1a2b3c4d", repetitions=2)

    assert exit_code == 1
    assert "--resume takes no other option" in capsys.readouterr().err


@pytest.mark.parametrize("sweep_id", ["../../outside", "sweep-1", "sweep-20261221T153000Z-XYZ"])
def test_a_malformed_sweep_id_is_refused(folders: Folders, sweep_id: str, capsys) -> None:
    exit_code = runner.eval_command(resume=sweep_id)

    assert exit_code == 1
    assert "is not a sweep id" in capsys.readouterr().err


def test_an_unknown_sweep_is_refused(folders: Folders, capsys) -> None:
    exit_code = runner.eval_command(resume="sweep-20261221T153000Z-1a2b3c4d")

    assert exit_code == 1
    assert "there is no manifest.json" in capsys.readouterr().err


def test_a_second_eval_on_the_same_sweep_is_refused_while_the_lock_is_held(
    folders: Folders, capsys
) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[1]))
    sweep_id = the_sweep(folders)
    lock = sweep_folder(folders.state, sweep_id) / runner.LOCK_FILE
    lock.write_text("4242\n", encoding="utf-8")  # another process drives the sweep
    llm = SweepLLM()

    exit_code = resume(llm, sweep_id)

    assert exit_code == 1
    assert "another `devteam eval` is driving this sweep" in capsys.readouterr().err
    assert llm.calls == []
    assert lock.exists()  # the lock of the other process is left alone


# --- B-18: when every run is final, the sweep is closed and the head hash is recorded ---


def test_a_finished_sweep_is_closed_with_the_head_of_the_event_log(
    folders: Folders, capsys
) -> None:
    exit_code = start(SweepLLM())

    sweep_id = the_sweep(folders)
    closure = load_closure(folders.state, sweep_id)
    manifest = load_manifest(folders.state, sweep_id)
    folder = sweep_folder(folders.state, sweep_id)
    with closing(connect(database_path(Settings()))) as conn:
        log = EventLog(conn)
        head = log.head()
        check = log.verify((closure.head_seq, closure.head_hash))
    assert exit_code == 0
    assert (closure.head_seq, closure.head_hash) == head
    assert check.ok
    assert (
        closure.manifest_sha256 == hashlib.sha256((folder / MANIFEST_FILE).read_bytes()).hexdigest()
    )
    assert closure.matches(manifest)
    assert [run.run_id for run in closure.runs] == [
        runs_of(folders, sweep_id)[entry_key(entry)][0] for entry in manifest.entries
    ]
    assert f"hash {closure.head_hash}" in capsys.readouterr().out
    assert not (folder / runner.LOCK_FILE).exists()


def test_a_closed_sweep_runs_nothing_more(folders: Folders, capsys) -> None:
    start(SweepLLM())
    sweep_id = the_sweep(folders)
    before = (sweep_folder(folders.state, sweep_id) / CLOSED_FILE).read_bytes()
    llm = SweepLLM()

    exit_code = resume(llm, sweep_id)

    assert exit_code == 0
    assert "closed already" in capsys.readouterr().out
    assert llm.calls == []
    assert (sweep_folder(folders.state, sweep_id) / CLOSED_FILE).read_bytes() == before


def test_a_sweep_whose_runs_are_all_final_is_closed_on_resume(folders: Folders) -> None:
    # As if the process had stopped after the last run and before the closing record.
    start(SweepLLM())
    sweep_id = the_sweep(folders)
    closed = sweep_folder(folders.state, sweep_id) / CLOSED_FILE
    first = load_closure(folders.state, sweep_id)
    closed.unlink()
    llm = SweepLLM()

    exit_code = resume(llm, sweep_id)

    again = load_closure(folders.state, sweep_id)
    assert exit_code == 0
    assert llm.calls == []
    assert again.runs == first.runs
    assert (again.head_seq, again.head_hash) == (first.head_seq, first.head_hash)


def test_a_damaged_closing_record_is_refused_without_quoting_it(folders: Folders) -> None:
    start(SweepLLM())
    sweep_id = the_sweep(folders)
    (sweep_folder(folders.state, sweep_id) / CLOSED_FILE).write_text(SECRET, encoding="utf-8")

    with pytest.raises(SweepFileError) as error:
        load_closure(folders.state, sweep_id)

    assert "damaged" in str(error.value) and SECRET not in str(error.value)


def test_a_closure_with_runs_of_other_entries_does_not_match(folders: Folders) -> None:
    start(SweepLLM())
    sweep_id = the_sweep(folders)
    closure = load_closure(folders.state, sweep_id)
    manifest = load_manifest(folders.state, sweep_id)

    shortened = SweepClosure(**(closure.model_dump() | {"runs": closure.model_dump()["runs"][1:]}))

    assert not shortened.matches(manifest)


# --- Which runs count ---


def test_only_runs_of_the_sweep_and_its_entries_count(folders: Folders) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))
    sweep_id = the_sweep(folders)
    task = PublicTask.model_validate_json((folders.public / "21.json").read_text("utf-8"))
    arguments = {"sweep_id": sweep_id, "variant": "single-oneshot", "repetition": 1}
    stranger = make_engine(SweepLLM()).run_in_sweep(task, **arguments)  # for no entry
    start(SweepLLM())  # a second sweep in the same database

    resume(SweepLLM(), sweep_id)

    named = {run.run_id for run in load_closure(folders.state, sweep_id).runs}
    own = {run_ids[-1] for key, run_ids in runs_of(folders, sweep_id).items() if key[0] != 21}
    assert named == own
    assert stranger not in named


def test_a_changed_event_log_is_refused(folders: Folders, capsys) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))
    sweep_id = the_sweep(folders)
    with closing(connect(database_path(Settings()))) as conn:  # an edit outside the app
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET created_at = 'edited' WHERE seq = 1")
    llm = SweepLLM()

    exit_code = resume(llm, sweep_id)

    assert exit_code == 1
    assert "the event log fails its hash check at event 1" in capsys.readouterr().err
    assert llm.calls == []


def test_a_manifest_changed_during_the_sweep_is_not_closed(folders: Folders, capsys) -> None:
    def change(request: LLMRequest) -> None:
        (path,) = folders.state.glob("sweeps/*/manifest.json")
        path.write_text(path.read_text("utf-8").replace('"seed": 7', '"seed": 8'), "utf-8")

    exit_code = start(SweepLLM(change))

    assert exit_code == 1
    assert "changed while it was running" in capsys.readouterr().err
    assert load_closure(folders.state, the_sweep(folders)) is None


# --- The lock and the files of a sweep ---


def test_a_sweep_closed_by_another_process_meanwhile_runs_nothing(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    start(SweepLLM())
    sweep_id = the_sweep(folders)
    answers = iter([None])  # the first look, before the lock: not closed yet
    monkeypatch.setattr(runner, "load_closure", lambda *args: next(answers, load_closure(*args)))
    capsys.readouterr()

    exit_code = resume(SweepLLM(), sweep_id)

    assert exit_code == 0
    assert "closed already" in capsys.readouterr().out


def test_a_lock_that_another_process_took_over_is_left_alone(folders: Folders) -> None:
    def take_over(request: LLMRequest) -> None:
        (lock,) = folders.state.glob("sweeps/*/lock")
        lock.write_text("4242\n", encoding="utf-8")

    start(SweepLLM(take_over))

    lock = sweep_folder(folders.state, the_sweep(folders)) / runner.LOCK_FILE
    assert lock.read_text("utf-8") == "4242\n"


def test_a_closing_record_is_never_replaced(folders: Folders) -> None:
    start(SweepLLM())
    closure = load_closure(folders.state, the_sweep(folders))

    with pytest.raises(FileExistsError, match="closed already"):
        manifest_module.write_closure(folders.state, closure)


def test_the_interrupted_runs_of_another_sweep_are_refused(folders: Folders, capsys) -> None:
    start(SweepLLM(), LoadingSandbox(fail_calls=[2]))
    sweep_id = the_sweep(folders)
    path = sweep_folder(folders.state, sweep_id) / INTERRUPTED_FILE
    other = path.read_text("utf-8").replace(sweep_id, "sweep-20261221T153000Z-1a2b3c4d")
    path.write_text(other, "utf-8")

    exit_code = resume(SweepLLM(), sweep_id)

    assert exit_code == 1
    assert "is of another sweep" in capsys.readouterr().err


def test_a_left_second_start_is_judged_by_its_own_calls(folders: Folders) -> None:
    def rejected(request: LLMRequest) -> None:
        raise ProviderError("the key was rejected")

    start(SweepLLM(), LoadingSandbox(fail_calls=[2], error=DOCKER_GONE))
    sweep_id = the_sweep(folders)
    path = sweep_folder(folders.state, sweep_id) / INTERRUPTED_FILE
    before = path.read_bytes()
    resume(SweepLLM(rejected), sweep_id)
    path.write_bytes(before)  # the record of start 2 was never written

    resume(SweepLLM(), sweep_id)

    first, second = load_interruptions(folders.state, sweep_id)
    assert (first.start, first.cause) == (1, "docker_failure")
    assert (second.start, second.cause) == (2, "other")


# --- Checks before anything is written ---


def test_a_held_out_list_needs_official(folders: Folders, capsys) -> None:
    llm = SweepLLM()

    refused = start(llm, task_list="heldout_100")
    message = capsys.readouterr().err
    exit_code = start(llm, task_list="heldout_100", official=True, repetitions=1)

    assert refused == 1
    assert "add --official" in message
    assert exit_code == 0
    assert llm.calls == ["Task 21: write f."]


def test_official_is_refused_for_the_dev_list(folders: Folders, capsys) -> None:
    exit_code = start(SweepLLM(), official=True)

    assert exit_code == 1
    assert "--official is for heldout_100 and extension only" in capsys.readouterr().err
    assert not (folders.state / "sweeps").exists()


@pytest.mark.parametrize(
    ("variants", "message"),
    [
        (["single-iter"], "needs the loop"),
        (["no-such-variant"], "no-such-variant"),
        (["single-oneshot", "single-oneshot"], "named twice"),
    ],
)
def test_a_variant_that_cannot_run_is_refused_before_anything_is_written(
    folders: Folders, variants: list[str], message: str, capsys
) -> None:
    llm = SweepLLM()

    exit_code = start(llm, variants=variants)

    assert exit_code == 1
    assert message in capsys.readouterr().err
    assert not (folders.state / "sweeps").exists()
    assert llm.calls == []


def test_a_task_without_a_public_record_is_refused_before_anything_is_written(
    folders: Folders, capsys
) -> None:
    (folders.public / "13.json").unlink()

    exit_code = start(SweepLLM())

    assert exit_code == 1
    assert "task 13: no public record" in capsys.readouterr().err
    assert not (folders.state / "sweeps").exists()


def test_a_missing_list_is_refused(folders: Folders, capsys) -> None:
    (folders.splits / "dev.txt").unlink()

    exit_code = start(SweepLLM())

    assert exit_code == 1
    assert "cannot read splits/dev.txt" in capsys.readouterr().err


def test_a_new_sweep_needs_variants_and_repetitions(folders: Folders, capsys) -> None:
    exit_code = runner.eval_command(task_list="dev")

    assert exit_code == 1
    assert "needs --list, --variants and --repetitions" in capsys.readouterr().err


def test_sweep_ids_cannot_leave_the_state_folder(tmp_path: Path) -> None:
    with pytest.raises(SweepFileError):
        sweep_folder(tmp_path, "sweep-20261221T153000Z-1a2b3c4d/../../x")
    assert manifest_module.sweep_folder(tmp_path, "sweep-20261221T153000Z-1a2b3c4d") == (
        tmp_path / "sweeps" / "sweep-20261221T153000Z-1a2b3c4d"
    )
