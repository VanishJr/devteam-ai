"""Pins a run of `single-oneshot` (backlog B-22): what the model is asked, what is stored.

The v0.1 pilot runs on `single-oneshot`, and the loop of B-22 is built into the same
engine and the same agents. This file is committed before any source change of B-22, and
its pinned values must not change in any commit of that item. If a test here fails, the
change under review altered `single-oneshot`: fix the change, not the pinned values. A
new version of pydantic or another way of counting in the scripted LLM would move them
too; neither belongs to B-22.

Every expected value is written out below; none is computed with the code under test.
IDs are the exception. A run id, an attempt id and the task id of a product run are new
for every run, and the id of an LLM call is a hash over a row with a timestamp. For
those the tests check that events, call log and artifacts name the same ones.

- The engine is built the way the application builds it (`launch.build_engine`), with the
  scripted LLM in place of the provider adapter and the fake sandbox in place of Docker.
  `build` and the test of `devteam run` replace both by name, as
  `tests/unit/test_launch.py` does. If a change renames them, these two places follow;
  the pinned values do not.
- Every test runs twice (the fixture `prompts`): with a prompts folder that holds only
  `VERSION`, `code.txt` and `repair.txt`, and with one that also holds templates of the
  loop's four kinds. The pinned values are the same in both. The texts are made up for
  this test; the folder of the repository is not read. If the loader gets a new rule
  for the loop's templates, `LOOP_TEMPLATES` follows it; `code.txt` and `repair.txt` of
  this test do not change.
- Some texts are awkward on purpose (spaces at both ends, CRLF, no final newline, an
  answer of more than 2,000 characters, an answer in a code fence): nothing on the way
  may strip, cut or repair a text.
- A response limit is the token cap, less what the run has used, less the input of the
  call. The scripted LLM counts the input as one token per four characters, rounded up.
- A hash is the SHA-256 of the stored text, which is written out next to it.
"""

import hashlib
import os
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from devteam.agents import templates as templates_module
from devteam.benchmark import public
from devteam.config import Settings
from devteam.domain.models import ExecutionReport, FunctionSignature, PublicTask, TaskSpec
from devteam.llm.call_log import LoggedCall, RunKey, read_calls
from devteam.llm.client import TokenUsage
from devteam.llm.fake import ScriptedLLM, Session, SessionStep
from devteam.orchestrator import launch
from devteam.orchestrator.engine import Engine, RunInterruptedError
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.fake import FakeSandbox, SandboxCall
from devteam.storage.artifacts import ArtifactStore
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

# A run needs a process with no scoring module loaded (tests/conftest.py).
pytestmark = pytest.mark.usefixtures("run_process")

# What the test feeds in.

CODE_TEMPLATE = (
    "Write the function.\n\nTask:\n${task}\n\nSignature:\n${signature}\n\n"
    "Examples:\n${examples}\n\nAnswer with JSON.\n"
)
REPAIR_TEMPLATE = (
    "Your answer was not valid.\n\nTask:\n${task}\n\nSignature:\n${signature}\n\n"
    "Examples:\n${examples}\n\nYour answer:\n${output}\n\nProblems:\n${problems}\n\n"
    "Answer again with JSON.\n"
)
# Templates of the loop's four kinds, for the second round of every test.
LOOP_TEMPLATES = {
    "plan": "Made up for the pin: plan.\n${task}\n",
    "tests": "Made up for the pin: tests.\n${task}\n",
    "change_request": "Made up for the pin: change request.\n${task}\n",
    "revise": "Made up for the pin: revise.\n${task}\n",
}
CODE = "def add(a, b):\n    return a + b\n"
VALID = '{"code":"def add(a, b):\\n    return a + b\\n"}'
NOT_JSON = "not json"
TASK = PublicTask(
    task_id=17,
    text="Write a function that adds two numbers.",
    signature=FunctionSignature(name="add", parameters=["a", "b"]),
)
TASK_WITHOUT_SIGNATURE = PublicTask(
    task_id=18, text="Write a function that doubles a number.", signature=None
)
# Between them, a task text and a code with spaces or newlines at both ends, CRLF and no
# final newline.
AWKWARD_TASK = PublicTask(
    task_id=19, text="  Write a function.\r\nKeep the spaces.  \n", signature=None
)
AWKWARD_CODE = "\n\ndef f():\r\n    return 1   "
AWKWARD_VALID = '{"code":"\\n\\ndef f():\\r\\n    return 1   "}'
# Answers that fail validation and go into the repair prompt as they are.
LONG_ANSWER = "  " + "x" * 2500 + " \n"  # 2,504 characters
FENCED_ANSWER = "```json\n" + VALID + "\n```"  # valid JSON, but inside a code fence
SPEC = TaskSpec(
    specification="Write add(a, b) that returns the sum of two numbers.",
    signature=FunctionSignature(name="add", parameters=["a", "b"]),
    visible_examples=["add(1, 2) == 3", "add(-1, 1) == 0"],
    held_back_checks=["assert add(2, 2) == 4"],
)
ADAPTER_PARAMETERS = {"provider": "scripted", "model": "scripted-llm", "effort": "medium"}


def load_report(load_error: str | None = None, end_reason: str = "completed") -> ExecutionReport:
    """The report of a load with no test."""
    return ExecutionReport(
        load_error=load_error, results=[], end_reason=end_reason, duration_s=0.1, image="fake"
    )


def step(
    text: str, call_kind: str = "code", stop: str = "end", output_tokens: int = 100
) -> SessionStep:
    """A scripted answer of the single agent's model, with 300 input tokens."""
    usage = TokenUsage(input_tokens=300, output_tokens=output_tokens)
    return SessionStep(role="single", call_kind=call_kind, text=text, usage=usage, stop=stop)


# The pinned values.

SCHEMA = {
    "additionalProperties": False,
    "properties": {"code": {"type": "string"}},
    "required": ["code"],
    "type": "object",
}
# The task has no examples: the empty part is left out, the template text around it stays.
CODE_REQUEST = {
    "role": "single",
    "call_kind": "code",
    "prompt_version": "pin-1",
    "parts": [
        {"origin": "template", "text": "Write the function.\n\nTask:\n"},
        {"origin": "task_field", "text": "Write a function that adds two numbers."},
        {"origin": "template", "text": "\n\nSignature:\n"},
        {"origin": "task_field", "text": "def add(a, b):"},
        {"origin": "template", "text": "\n\nExamples:\n"},
        {"origin": "template", "text": "\n\nAnswer with JSON.\n"},
    ],
    "output_schema": SCHEMA,
}
PRODUCT_CODE_REQUEST = {
    "role": "single",
    "call_kind": "code",
    "prompt_version": "pin-1",
    "parts": [
        {"origin": "template", "text": "Write the function.\n\nTask:\n"},
        {"origin": "task_field", "text": "Write add(a, b) that returns the sum of two numbers."},
        {"origin": "template", "text": "\n\nSignature:\n"},
        {"origin": "task_field", "text": "def add(a, b):"},
        {"origin": "template", "text": "\n\nExamples:\n"},
        {"origin": "task_field", "text": "add(1, 2) == 3\nadd(-1, 1) == 0"},
        {"origin": "template", "text": "\n\nAnswer with JSON.\n"},
    ],
    "output_schema": SCHEMA,
}
NO_SIGNATURE_CODE_REQUEST = {
    "role": "single",
    "call_kind": "code",
    "prompt_version": "pin-1",
    "parts": [
        {"origin": "template", "text": "Write the function.\n\nTask:\n"},
        {"origin": "task_field", "text": "Write a function that doubles a number."},
        {"origin": "template", "text": "\n\nSignature:\n"},
        {"origin": "template", "text": "\n\nExamples:\n"},
        {"origin": "template", "text": "\n\nAnswer with JSON.\n"},
    ],
    "output_schema": SCHEMA,
}


def repair_request(output: str, problems: str) -> dict[str, Any]:
    """The pinned repair request of task 17 for one answer and what was wrong with it."""
    return {
        "role": "single",
        "call_kind": "repair",
        "prompt_version": "pin-1",
        "parts": [
            {"origin": "template", "text": "Your answer was not valid.\n\nTask:\n"},
            {"origin": "task_field", "text": "Write a function that adds two numbers."},
            {"origin": "template", "text": "\n\nSignature:\n"},
            {"origin": "task_field", "text": "def add(a, b):"},
            {"origin": "template", "text": "\n\nExamples:\n"},
            {"origin": "template", "text": "\n\nYour answer:\n"},
            {"origin": "model_output", "text": output},
            {"origin": "template", "text": "\n\nProblems:\n"},
            {"origin": "model_output", "text": problems},
            {"origin": "template", "text": "\n\nAnswer again with JSON.\n"},
        ],
        "output_schema": SCHEMA,
    }


NOT_JSON_REPAIR_REQUEST = repair_request(NOT_JSON, "json_invalid")
TOKEN_CAP = 30_000
CODE_LIMIT = 29_968  # the prompt has 125 characters: 32 tokens
PRODUCT_CODE_LIMIT = 29_958  # 168 characters: 42 tokens
NO_SIGNATURE_CODE_LIMIT = 29_972  # 111 characters: 28 tokens
# 400 tokens of the code call are used; the repair prompt has 185 characters: 47 tokens.
NOT_JSON_REPAIR_LIMIT = 29_553
LOGGED_PARAMETERS = {
    "provider": "scripted",
    "model": "scripted-llm",
    "effort": "medium",
    "token_cap": 30_000,
}
# The limits the settings of `build` ask for; none of them is a default.
LIMITS = SandboxLimits(timeout_s=7, memory_mb=128, cpus=0.5, pids=32, scratch_mb=8, output_mb=2)
LOAD = SandboxCall(code=CODE, tests=(), limits=LIMITS)


def sha256(text: str) -> str:
    """The hash under which the artifact store keeps `text`."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


TASK_HASH = sha256(
    '{"task_id":17,"text":"Write a function that adds two numbers.",'
    '"signature":{"name":"add","parameters":["a","b"]}}'
)
TASK_WITHOUT_SIGNATURE_HASH = sha256(
    '{"task_id":18,"text":"Write a function that doubles a number.","signature":null}'
)
# The task as the user submitted it, held-back check included: it is stored, not shown.
SPEC_HASH = sha256(
    '{"specification":"Write add(a, b) that returns the sum of two numbers.",'
    '"signature":{"name":"add","parameters":["a","b"]},'
    '"visible_examples":["add(1, 2) == 3","add(-1, 1) == 0"],'
    '"held_back_checks":["assert add(2, 2) == 4"]}'
)
AWKWARD_TASK_HASH = sha256(
    '{"task_id":19,"text":"  Write a function.\\r\\nKeep the spaces.  \\n","signature":null}'
)
CODE_HASH = sha256("def add(a, b):\n    return a + b\n")
AWKWARD_CODE_HASH = sha256("\n\ndef f():\r\n    return 1   ")
LOADED_HASH = sha256(
    '{"load_error":null,"results":[],"end_reason":"completed","duration_s":0.1,"image":"fake"}'
)
LOAD_ERROR_HASH = sha256(
    '{"load_error":"SyntaxError: invalid syntax","results":[],"end_reason":"completed",'
    '"duration_s":0.1,"image":"fake"}'
)
LOAD_TIMEOUT_HASH = sha256(
    '{"load_error":null,"results":[],"end_reason":"timeout","duration_s":0.1,"image":"fake"}'
)
SWEEP_KEY = RunKey(sweep_id="pin", task_id="17", variant="single-oneshot", repetition=1)
SWEEP_SUBMITTED = (
    "task_submitted",
    {
        "task_hash": TASK_HASH,
        "variant": "single-oneshot",
        "mode": "benchmark",
        "sweep_id": "pin",
        "repetition": 1,
    },
)
# A benchmark run outside a sweep stores no sweep and no repetition.
BENCHMARK_SUBMITTED = (
    "task_submitted",
    {"task_hash": TASK_HASH, "variant": "single-oneshot", "mode": "benchmark"},
)


def events_after_the_task(
    call_id: str, tokens_used: int, report_hash: str = LOADED_HASH, loaded: bool = True
) -> list[tuple[str, dict[str, Any]]]:
    """The pinned events of a run that got its revision, after `task_submitted`."""
    return [
        (
            "revision_created",
            {
                "revision": 1,
                "code_hash": CODE_HASH,
                "llm_call_id": call_id,
                "tokens_used": tokens_used,
            },
        ),
        ("load_checked", {"revision": 1, "report_hash": report_hash, "loaded": loaded}),
        ("run_ready_for_review", {"revision": 1}),
    ]


class ScriptedAdapter(ScriptedLLM):
    """The scripted LLM with the `call_parameters` that an adapter has."""

    call_parameters = ADAPTER_PARAMETERS


@dataclass(frozen=True)
class StoredRun:
    """A run as the event log keeps it."""

    project_id: str
    task_id: str
    events: list[tuple[str, dict[str, Any]]]  # type and payload, in order


@dataclass
class Pinned:
    """The engine of a test with its scripted parts."""

    engine: Engine | None  # None where the command under test builds its own
    llm: ScriptedAdapter
    sandbox: FakeSandbox
    database: Path

    def sent(self) -> list[tuple[dict[str, Any], int]]:
        """Every request the provider got, as plain data, with its response limit."""
        return [(call.request.model_dump(), call.max_output_tokens) for call in self.llm.calls]

    def logged(self, sweep_id: str) -> list[LoggedCall]:
        """The call log of one run; a run outside a sweep is a sweep named by its run id."""
        with closing(connect(self.database)) as conn:
            return read_calls(conn, sweep_id)

    def stored(self, run_id: str) -> StoredRun:
        """The events of the run. Checks that all of them carry the same IDs of one run."""
        with closing(connect(self.database)) as conn:
            events = EventLog(conn).read_run(run_id)
        [(project_id, task_id, attempt_id)] = {
            (event.project_id, event.task_id, event.attempt_id) for event in events
        }
        assert len({task_id, attempt_id, run_id}) == 3
        assert all(event.run_id == run_id for event in events)
        assert all(
            (event.parent_attempt_id, event.retry_from_seq) == (None, None) for event in events
        )
        return StoredRun(
            project_id, task_id, [(event.event_type, event.payload) for event in events]
        )

    def artifacts(self) -> set[str]:
        """The hash of every artifact in the database."""
        with closing(connect(self.database)) as conn:
            return {row[0] for row in conn.execute("SELECT hash FROM artifacts")}

    def events_in_the_log(self) -> int:
        """How many events the whole log holds, whatever run they belong to."""
        with closing(connect(self.database)) as conn:
            return len(EventLog(conn).read_all())

    def calls_linked_to(self, artifact_hash: str) -> list[str]:
        """The ids of the LLM calls that the artifact store links to an artifact."""
        with closing(connect(self.database)) as conn:
            return ArtifactStore(conn).llm_calls(artifact_hash)


@pytest.fixture(autouse=True, params=[False, True], ids=["no loop templates", "loop templates"])
def prompts(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompts folder of the test, without or with the loop's templates, and no setting
    from the shell: every `DEVTEAM_` variable and provider key is removed."""
    folder = tmp_path / "prompts"
    folder.mkdir()
    (folder / "VERSION").write_text("pin-1\n", encoding="utf-8")
    (folder / "code.txt").write_text(CODE_TEMPLATE, encoding="utf-8")
    (folder / "repair.txt").write_text(REPAIR_TEMPLATE, encoding="utf-8")
    if request.param:
        for kind, text in LOOP_TEMPLATES.items():
            (folder / f"{kind}.txt").write_text(text, encoding="utf-8")
    monkeypatch.setattr(templates_module, "PROMPTS_DIR", folder)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for name in list(os.environ):  # the settings match these names in any letter case
        if name.upper().startswith("DEVTEAM_") or name.upper().endswith("_API_KEY"):
            monkeypatch.delenv(name)


def build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[SessionStep],
    reports: list[ExecutionReport],
    token_cap: int = TOKEN_CAP,
) -> Pinned:
    """Build the engine from settings, as `devteam run` and `devteam serve` do."""
    llm = ScriptedAdapter(Session(steps=steps))
    sandbox = FakeSandbox(reports)
    monkeypatch.setattr(launch, "AnthropicAdapter", SimpleNamespace(from_settings=lambda _: llm))
    monkeypatch.setattr(launch, "DockerSandbox", lambda: sandbox)
    settings = Settings(
        _env_file=None,  # the `.env` file of the repository is not read
        anthropic_api_key="test-key-not-real",  # never used: the adapter is replaced
        token_cap_per_run=token_cap,
        state_dir=tmp_path / "var",
        sandbox_timeout_s=7,
        sandbox_memory_mb=128,
        sandbox_cpus=0.5,
        sandbox_pids=32,
        sandbox_scratch_mb=8,
        sandbox_output_mb=2,
    )
    return Pinned(launch.build_engine(settings), llm, sandbox, tmp_path / "var" / "devteam.db")


def run_in_sweep(pinned: Pinned) -> str:
    """Run task 17 as repetition 1 of the sweep "pin" and return the run id."""
    return pinned.engine.run_in_sweep(TASK, sweep_id="pin", variant="single-oneshot", repetition=1)


# A run that gets its revision.


def test_the_code_call_of_a_sweep_run_and_what_it_stores_are_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = build(tmp_path, monkeypatch, [step(VALID)], [load_report()])

    run_id = run_in_sweep(pinned)

    assert pinned.sent() == [(CODE_REQUEST, CODE_LIMIT)]
    assert pinned.llm.counted == [call.request for call in pinned.llm.calls]
    [call] = pinned.logged("pin")
    assert (call.run, call.step, call.attempt, call.outcome) == (SWEEP_KEY, 1, 1, "response")
    assert (call.request.model_dump(), call.max_output_tokens) == (CODE_REQUEST, CODE_LIMIT)
    assert call.parameters == LOGGED_PARAMETERS
    stored = pinned.stored(run_id)
    assert (stored.project_id, stored.task_id) == ("pin", "17")
    assert stored.events == [SWEEP_SUBMITTED, *events_after_the_task(call.call_id, 400)]
    assert pinned.calls_linked_to(CODE_HASH) == [call.call_id]
    assert pinned.calls_linked_to(TASK_HASH) == pinned.calls_linked_to(LOADED_HASH) == []
    # Nothing else is stored: three artifacts and the four events of this run.
    assert pinned.artifacts() == {TASK_HASH, CODE_HASH, LOADED_HASH}
    assert pinned.events_in_the_log() == 4
    assert pinned.sandbox.calls == [LOAD]


@pytest.mark.parametrize(
    ("answer", "stop", "problems", "repair_limit"),
    [
        (NOT_JSON, "end", "json_invalid", NOT_JSON_REPAIR_LIMIT),
        ("{}", "end", "code: missing", 29_555),  # 180 characters: 45 tokens
        ('{"code": " "}', "end", "code: value_error", 29_551),  # 195 characters: 49 tokens
        ('{"code": "x", "tests": []}', "end", "tests: extra_forbidden", 29_546),  # 213: 54
        # Two problems, one per line. 214 characters: 54 tokens.
        ('{"tests": []}', "end", "code: missing\ntests: extra_forbidden", 29_546),
        # An answer cut off below the cap is treated like any answer. 195 characters: 49.
        ('{"code":"def add(a', "max_tokens", "json_invalid", 29_551),
        # A long answer goes into the repair prompt whole. 2,681 characters: 671 tokens.
        (LONG_ANSWER, "end", "json_invalid", 28_929),
        # A code fence is not removed before validation. 234 characters: 59 tokens.
        (FENCED_ANSWER, "end", "json_invalid", 29_541),
    ],
)
def test_the_repair_call_and_what_it_stores_are_pinned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    stop: str,
    problems: str,
    repair_limit: int,
) -> None:
    steps = [step(answer, stop=stop), step(VALID, "repair")]
    pinned = build(tmp_path, monkeypatch, steps, [load_report()])

    run_id = run_in_sweep(pinned)

    repair = repair_request(answer, problems)
    assert pinned.sent() == [(CODE_REQUEST, CODE_LIMIT), (repair, repair_limit)]
    assert pinned.llm.counted == [call.request for call in pinned.llm.calls]
    code_call, repair_call = pinned.logged("pin")
    assert [(call.run, call.step, call.attempt) for call in (code_call, repair_call)] == [
        (SWEEP_KEY, 1, 1),
        (SWEEP_KEY, 2, 1),
    ]
    assert (code_call.request.model_dump(), code_call.max_output_tokens) == (
        CODE_REQUEST,
        CODE_LIMIT,
    )
    assert (repair_call.request.model_dump(), repair_call.max_output_tokens) == (
        repair,
        repair_limit,
    )
    assert code_call.parameters == repair_call.parameters == LOGGED_PARAMETERS
    # The revision comes from the repair call, and both calls are counted.
    assert pinned.stored(run_id).events == [
        SWEEP_SUBMITTED,
        *events_after_the_task(repair_call.call_id, 800),
    ]
    assert pinned.calls_linked_to(CODE_HASH) == [repair_call.call_id]
    # A failed answer is kept as it is, in the call log only: it is no artifact.
    assert code_call.response.text == answer
    assert pinned.artifacts() == {TASK_HASH, CODE_HASH, LOADED_HASH}
    assert pinned.events_in_the_log() == 4
    assert pinned.sandbox.calls == [LOAD]


def test_the_code_call_of_a_product_run_and_what_it_stores_are_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = build(tmp_path, monkeypatch, [step(VALID)], [load_report()])

    run_id = pinned.engine.start_run(SPEC)

    # The examples are shown; the held-back check is not.
    assert pinned.sent() == [(PRODUCT_CODE_REQUEST, PRODUCT_CODE_LIMIT)]
    assert pinned.llm.counted == [call.request for call in pinned.llm.calls]
    stored = pinned.stored(run_id)
    [call] = pinned.logged(run_id)  # a run outside a sweep is a sweep of its own
    assert call.run == RunKey(
        sweep_id=run_id, task_id=stored.task_id, variant="single-oneshot", repetition=1
    )
    assert (call.request.model_dump(), call.max_output_tokens) == (
        PRODUCT_CODE_REQUEST,
        PRODUCT_CODE_LIMIT,
    )
    assert call.parameters == LOGGED_PARAMETERS
    assert stored.project_id == "default"
    assert stored.events == [
        (
            "task_submitted",
            {"task_hash": SPEC_HASH, "variant": "single-oneshot", "mode": "product"},
        ),
        *events_after_the_task(call.call_id, 400),
    ]
    assert pinned.artifacts() == {SPEC_HASH, CODE_HASH, LOADED_HASH}
    assert pinned.events_in_the_log() == 4
    assert pinned.sandbox.calls == [LOAD]


def test_the_code_call_for_a_task_without_a_signature_is_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = build(tmp_path, monkeypatch, [step(VALID)], [load_report()])

    run_id = pinned.engine.run_public_task(TASK_WITHOUT_SIGNATURE)

    assert pinned.sent() == [(NO_SIGNATURE_CODE_REQUEST, NO_SIGNATURE_CODE_LIMIT)]
    stored = pinned.stored(run_id)
    [call] = pinned.logged(run_id)
    assert call.run == RunKey(sweep_id=run_id, task_id="18", variant="single-oneshot", repetition=1)
    assert call.parameters == LOGGED_PARAMETERS
    assert (stored.project_id, stored.task_id) == ("benchmark", "18")
    assert stored.events == [
        (
            "task_submitted",
            {
                "task_hash": TASK_WITHOUT_SIGNATURE_HASH,
                "variant": "single-oneshot",
                "mode": "benchmark",
            },
        ),
        *events_after_the_task(call.call_id, 400),
    ]
    assert pinned.artifacts() == {TASK_WITHOUT_SIGNATURE_HASH, CODE_HASH, LOADED_HASH}
    assert pinned.events_in_the_log() == 4


def test_a_task_text_and_a_code_are_passed_on_and_stored_exactly_as_they_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = build(tmp_path, monkeypatch, [step(AWKWARD_VALID)], [load_report()])

    run_id = pinned.engine.run_public_task(AWKWARD_TASK)

    [(request, limit)] = pinned.sent()
    assert request["parts"][1] == {
        "origin": "task_field",
        "text": "  Write a function.\r\nKeep the spaces.  \n",
    }
    assert limit == 29_972  # 112 characters: 28 tokens
    [call] = pinned.logged(run_id)
    assert pinned.stored(run_id).events == [
        (
            "task_submitted",
            {"task_hash": AWKWARD_TASK_HASH, "variant": "single-oneshot", "mode": "benchmark"},
        ),
        (
            "revision_created",
            {
                "revision": 1,
                "code_hash": AWKWARD_CODE_HASH,
                "llm_call_id": call.call_id,
                "tokens_used": 400,
            },
        ),
        ("load_checked", {"revision": 1, "report_hash": LOADED_HASH, "loaded": True}),
        ("run_ready_for_review", {"revision": 1}),
    ]
    assert pinned.artifacts() == {AWKWARD_TASK_HASH, AWKWARD_CODE_HASH, LOADED_HASH}
    assert pinned.sandbox.calls == [SandboxCall(code=AWKWARD_CODE, tests=(), limits=LIMITS)]


def test_devteam_run_makes_the_same_run_as_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    # The body of `devteam run`, with made-up frozen lists and a made-up public record.
    llm = ScriptedAdapter(Session(steps=[step(VALID)]))
    sandbox = FakeSandbox([load_report()])
    monkeypatch.setattr(launch, "AnthropicAdapter", SimpleNamespace(from_settings=lambda _: llm))
    monkeypatch.setattr(launch, "DockerSandbox", lambda: sandbox)
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "17.json").write_text(TASK.model_dump_json(), encoding="utf-8")
    (tmp_path / "splits").mkdir()
    for name, task_id in {"dev": 17, "heldout_100": 2001, "extension": 3001}.items():
        (tmp_path / "splits" / f"{name}.txt").write_text(f"{task_id}\n", encoding="utf-8")
    monkeypatch.setattr(public, "SPLITS_DIR", tmp_path / "splits")
    settings = {
        "DEVTEAM_STATE_DIR": str(tmp_path / "var"),
        "DEVTEAM_PUBLIC_DATA_DIR": str(tmp_path / "public"),
        "DEVTEAM_TOKEN_CAP_PER_RUN": "30000",
        "DEVTEAM_SANDBOX_TIMEOUT_S": "7",
        "DEVTEAM_SANDBOX_MEMORY_MB": "128",
        "DEVTEAM_SANDBOX_CPUS": "0.5",
        "DEVTEAM_SANDBOX_PIDS": "32",
        "DEVTEAM_SANDBOX_SCRATCH_MB": "8",
        "DEVTEAM_SANDBOX_OUTPUT_MB": "2",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    database = tmp_path / "var" / "devteam.db"
    pinned = Pinned(None, llm, sandbox, database)  # the command builds its own engine

    exit_code = launch.run_command(17, "single-oneshot")

    assert exit_code == 0
    assert pinned.sent() == [(CODE_REQUEST, CODE_LIMIT)]
    with closing(connect(database)) as conn:
        [submitted, *_] = EventLog(conn).read_all()
    run_id = submitted.run_id
    assert capsys.readouterr().out == (
        f"run {run_id}: run_ready_for_review (database {database})\n"
    )
    [call] = pinned.logged(run_id)
    assert call.run == RunKey(sweep_id=run_id, task_id="17", variant="single-oneshot", repetition=1)
    assert call.parameters == LOGGED_PARAMETERS
    stored = pinned.stored(run_id)
    assert (stored.project_id, stored.task_id) == ("benchmark", "17")
    assert stored.events == [BENCHMARK_SUBMITTED, *events_after_the_task(call.call_id, 400)]
    assert pinned.artifacts() == {TASK_HASH, CODE_HASH, LOADED_HASH}
    assert pinned.events_in_the_log() == 4
    assert pinned.sandbox.calls == [LOAD]


@pytest.mark.parametrize(
    ("report", "report_hash"),
    [
        (load_report(load_error="SyntaxError: invalid syntax"), LOAD_ERROR_HASH),
        (load_report(end_reason="timeout"), LOAD_TIMEOUT_HASH),
    ],
)
def test_a_revision_that_does_not_load_is_recorded_and_still_goes_to_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: ExecutionReport, report_hash: str
) -> None:
    pinned = build(tmp_path, monkeypatch, [step(VALID)], [report])

    run_id = pinned.engine.run_public_task(TASK)

    [call] = pinned.logged(run_id)
    assert pinned.stored(run_id).events == [
        BENCHMARK_SUBMITTED,
        *events_after_the_task(call.call_id, 400, report_hash, loaded=False),
    ]
    assert pinned.artifacts() == {TASK_HASH, CODE_HASH, report_hash}
    assert pinned.events_in_the_log() == 4
    assert pinned.sandbox.calls == [LOAD]


def test_a_sweep_run_started_again_with_its_key_is_answered_from_the_call_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One scripted answer: a second provider call would fail the test.
    pinned = build(tmp_path, monkeypatch, [step(VALID)], [load_report(), load_report()])
    first = run_in_sweep(pinned)

    second = run_in_sweep(pinned)

    assert second != first
    assert pinned.sent() == [(CODE_REQUEST, CODE_LIMIT)]
    assert len(pinned.llm.counted) == 1
    [call] = pinned.logged("pin")
    # The new run has the stored answer and its tokens, and loads the code again.
    expected = [SWEEP_SUBMITTED, *events_after_the_task(call.call_id, 400)]
    assert pinned.stored(first).events == pinned.stored(second).events == expected
    assert pinned.calls_linked_to(CODE_HASH) == [call.call_id]
    assert pinned.artifacts() == {TASK_HASH, CODE_HASH, LOADED_HASH}
    assert pinned.events_in_the_log() == 8
    assert pinned.sandbox.calls == [LOAD, LOAD]


def test_a_valid_answer_cut_off_below_the_cap_is_the_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The gateway ends a run only for an answer cut off at the cap; here 29,600 are left.
    pinned = build(tmp_path, monkeypatch, [step(VALID, stop="max_tokens")], [load_report()])

    run_id = run_in_sweep(pinned)

    assert pinned.sent() == [(CODE_REQUEST, CODE_LIMIT)]
    [call] = pinned.logged("pin")
    assert pinned.stored(run_id).events == [
        SWEEP_SUBMITTED,
        *events_after_the_task(call.call_id, 400),
    ]
    assert pinned.artifacts() == {TASK_HASH, CODE_HASH, LOADED_HASH}
    assert pinned.events_in_the_log() == 4


def test_a_sweep_run_interrupted_in_its_repair_call_goes_on_from_the_call_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = SessionStep(role="single", call_kind="repair", error="fatal")
    steps = [step(NOT_JSON), failing, step(VALID, "repair")]
    pinned = build(tmp_path, monkeypatch, steps, [load_report()])
    with pytest.raises(RunInterruptedError) as interrupted:
        run_in_sweep(pinned)

    second = run_in_sweep(pinned)

    # The code call is answered from the log; only the repair call goes out again.
    repair = (NOT_JSON_REPAIR_REQUEST, NOT_JSON_REPAIR_LIMIT)
    assert pinned.sent() == [(CODE_REQUEST, CODE_LIMIT), repair, repair]
    logged = pinned.logged("pin")
    assert [(call.step, call.attempt, call.outcome) for call in logged] == [
        (1, 1, "response"),
        (2, 1, "fatal_error"),
        (2, 2, "response"),
    ]
    assert pinned.stored(interrupted.value.run_id).events == [SWEEP_SUBMITTED]
    assert pinned.stored(second).events == [
        SWEEP_SUBMITTED,
        *events_after_the_task(logged[-1].call_id, 800),  # both answered calls are counted
    ]
    assert pinned.artifacts() == {TASK_HASH, CODE_HASH, LOADED_HASH}
    assert pinned.events_in_the_log() == 5  # one of the first run, four of the second
    assert pinned.sandbox.calls == [LOAD]


# A run that ends without a revision.


@pytest.mark.parametrize(
    ("steps", "token_cap", "sent", "counted", "last_event"),
    [
        pytest.param(
            [step(NOT_JSON), step("still not", "repair")],
            TOKEN_CAP,
            [(CODE_REQUEST, CODE_LIMIT), (NOT_JSON_REPAIR_REQUEST, NOT_JSON_REPAIR_LIMIT)],
            2,
            ("run_failed", {"reason": "malformed_output"}),
            id="the repair call fails too",
        ),
        pytest.param(
            [step(VALID, stop="refusal")],  # even a refused answer that would validate
            TOKEN_CAP,
            [(CODE_REQUEST, CODE_LIMIT)],
            1,
            ("run_failed", {"reason": "malformed_output"}),
            id="a refusal gets no repair call",
        ),
        pytest.param(
            [step(NOT_JSON), step(VALID, "repair", stop="refusal")],
            TOKEN_CAP,
            [(CODE_REQUEST, CODE_LIMIT), (NOT_JSON_REPAIR_REQUEST, NOT_JSON_REPAIR_LIMIT)],
            2,
            ("run_failed", {"reason": "malformed_output"}),
            id="the repair call is refused",
        ),
        pytest.param(
            # 300 + 29,000 tokens leave 700, less than the smallest response allowed (2,000).
            [step(VALID, stop="max_tokens", output_tokens=29_000)],
            TOKEN_CAP,
            [(CODE_REQUEST, CODE_LIMIT)],
            1,
            ("run_budget_exhausted", {"final_revision": None}),
            id="the code call is cut off at the cap",
        ),
        pytest.param(
            # 300 + 27,800 used and 47 input tokens of the repair call leave 1,853.
            [step(NOT_JSON, output_tokens=27_800)],
            TOKEN_CAP,
            [(CODE_REQUEST, CODE_LIMIT)],
            2,  # the repair call was counted and then refused
            ("run_budget_exhausted", {"final_revision": None}),
            id="the cap refuses the repair call",
        ),
        pytest.param(
            [],  # a cap of 2,000 less 32 input tokens leaves 1,968
            2_000,
            [],
            1,
            ("run_budget_exhausted", {"final_revision": None}),
            id="the cap refuses the code call",
        ),
    ],
)
def test_a_run_that_ends_without_a_revision_is_pinned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[SessionStep],
    token_cap: int,
    sent: list[tuple[dict[str, Any], int]],
    counted: int,
    last_event: tuple[str, dict[str, Any]],
) -> None:
    pinned = build(tmp_path, monkeypatch, steps, [], token_cap=token_cap)

    run_id = pinned.engine.run_public_task(TASK)

    assert pinned.sent() == sent
    assert len(pinned.llm.counted) == counted
    logged = pinned.logged(run_id)
    assert len(logged) == len(sent)
    assert all(call.parameters == LOGGED_PARAMETERS for call in logged)
    stored = pinned.stored(run_id)
    assert (stored.project_id, stored.task_id) == ("benchmark", "17")
    assert stored.events == [BENCHMARK_SUBMITTED, last_event]
    assert pinned.artifacts() == {TASK_HASH}  # no answer was stored, as code or otherwise
    assert pinned.events_in_the_log() == 2
    assert pinned.sandbox.calls == []


# A run that is interrupted: no final event.


def test_a_provider_error_leaves_the_run_without_a_final_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = SessionStep(role="single", call_kind="code", error="fatal")
    pinned = build(tmp_path, monkeypatch, [failing], [])

    with pytest.raises(RunInterruptedError) as interrupted:
        pinned.engine.run_public_task(TASK)

    run_id = interrupted.value.run_id
    assert type(interrupted.value.__cause__).__name__ == "ProviderError"
    assert pinned.sent() == [(CODE_REQUEST, CODE_LIMIT)]
    assert [(call.step, call.attempt, call.outcome) for call in pinned.logged(run_id)] == [
        (1, 1, "fatal_error")
    ]
    assert pinned.stored(run_id).events == [BENCHMARK_SUBMITTED]
    assert pinned.artifacts() == {TASK_HASH}
    assert pinned.events_in_the_log() == 1


def test_a_sandbox_error_leaves_the_run_without_a_final_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = build(tmp_path, monkeypatch, [step(VALID)], [])  # the fake sandbox has no report

    with pytest.raises(RunInterruptedError) as interrupted:
        pinned.engine.run_public_task(TASK)

    run_id = interrupted.value.run_id
    [call] = pinned.logged(run_id)
    assert pinned.stored(run_id).events == [
        BENCHMARK_SUBMITTED,
        events_after_the_task(call.call_id, 400)[0],  # the revision is kept, nothing after it
    ]
    assert pinned.artifacts() == {TASK_HASH, CODE_HASH}
    assert pinned.events_in_the_log() == 2
