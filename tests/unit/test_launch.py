"""Building the engine from the settings and the command `devteam run` (backlog B-16, #76).

The end-to-end tests go through `devteam.cli.main`, as a person would. The provider
adapter is replaced by the scripted LLM and the Docker sandbox by the fake sandbox: no
network, no Docker, no code is run. The templates are stubs made of placeholders only,
written to a folder of the test: no template may exist before B-09. The settings come
from environment variables set here; the `.env` file of the repository is not read.

The frozen lists are made-up task IDs in a folder of the test as well. No test reads or
writes `splits/` of the repository.
"""

import os
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from devteam import cli
from devteam.agents import templates as templates_module
from devteam.agents.single import SingleAgent
from devteam.benchmark import public
from devteam.config import Settings, SettingsError
from devteam.domain.events import read_event
from devteam.domain.models import (
    CodeRevision,
    ExecutionReport,
    FunctionSignature,
    PublicTask,
)
from devteam.llm.anthropic_adapter import AnthropicAdapter
from devteam.llm.call_log import read_calls
from devteam.llm.client import RequestPart, TokenUsage
from devteam.llm.fake import ScriptedLLM, Session, SessionStep
from devteam.orchestrator import launch
from devteam.orchestrator.engine import Engine
from devteam.orchestrator.scoring_guard import scoring_modules_in
from devteam.sandbox.docker_runner import DockerSandbox
from devteam.sandbox.fake import FakeSandbox, SandboxCall
from devteam.storage.artifacts import ArtifactStore
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

pytestmark = pytest.mark.usefixtures("run_process")

CODE = "def add(a, b):\n    return a + b\n"
TASK = PublicTask(
    task_id=17,
    text="Write a function that adds two numbers.",
    signature=FunctionSignature(name="add", parameters=["a", "b"]),
)
PARAMETERS = {"provider": "scripted", "model": "scripted-llm", "effort": "medium"}
STUB_TEXTS = {"code": "${task}${signature}", "repair": "${task}${output}${problems}"}
LOADED = ExecutionReport(
    load_error=None, results=[], end_reason="completed", duration_s=0.1, image="fake"
)
# Made-up frozen lists. Task 17 has a public record; 18 and 99 are dev tasks without one.
LISTS = {"dev": [17, 18, 99], "heldout_100": [2001, 2002], "extension": [3001]}
DEV_TASKS_ONLY = "`devteam run` accepts only tasks in splits/dev.txt"


def step(text: str, call_kind: str = "code") -> SessionStep:
    """A scripted answer of the single agent's model."""
    usage = TokenUsage(input_tokens=300, output_tokens=100)
    return SessionStep(role="single", call_kind=call_kind, text=text, usage=usage)


class ScriptedAdapter(ScriptedLLM):
    """The scripted LLM with the `call_parameters` that an adapter has."""

    call_parameters = PARAMETERS


class Folders(SimpleNamespace):
    """The folders a test runs in: state, public data, prompts and the frozen lists."""

    state: Path
    public: Path
    prompts: Path
    splits: Path


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Folders:
    """Settings from the environment only, a public record of task 17, stub templates
    and the made-up lists `LISTS`, in which task 17 is a dev task.

    Every DEVTEAM_ variable and provider key of the shell is removed first, so the test
    sees the defaults of `Settings` plus what it sets itself.
    """
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for name in list(os.environ):
        if name.startswith("DEVTEAM_") or name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name)
    found = Folders(
        state=tmp_path / "var",
        public=tmp_path / "public",
        prompts=tmp_path / "p",
        splits=tmp_path / "splits",
    )
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(found.state))
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(found.public))
    found.public.mkdir()
    (found.public / "17.json").write_text(TASK.model_dump_json(), encoding="utf-8")
    found.prompts.mkdir()
    (found.prompts / "VERSION").write_text("test-stub\n", encoding="utf-8")
    for kind, text in STUB_TEXTS.items():
        (found.prompts / f"{kind}.txt").write_text(text, encoding="utf-8")
    monkeypatch.setattr(templates_module, "PROMPTS_DIR", found.prompts)
    found.splits.mkdir()
    monkeypatch.setattr(public, "SPLITS_DIR", found.splits)
    write_lists(found, **LISTS)
    return found


def write_lists(folders: Folders, **task_ids: list[int]) -> None:
    """Write frozen lists of the test, one task ID per line; a list not named stays as it is."""
    for name, ids in task_ids.items():
        lines = "".join(f"{task_id}\n" for task_id in ids)
        (folders.splits / f"{name}.txt").write_text(lines, encoding="utf-8")


def use_a_run_that_would_succeed(monkeypatch: pytest.MonkeyPatch) -> ScriptedAdapter:
    """Script the model and the sandbox so that a run of task 17 ends ready for review.

    A test of a refusal uses it: without the refusal, the command would return 0.
    """
    llm, _ = use_scripted_parts(
        monkeypatch, [step(CodeRevision(code=CODE).model_dump_json())], [LOADED]
    )
    return llm


def use_scripted_parts(
    monkeypatch: pytest.MonkeyPatch, steps: list[SessionStep], reports: list[ExecutionReport]
) -> tuple[ScriptedAdapter, FakeSandbox]:
    """Make `build_engine` use the scripted LLM and the fake sandbox."""
    llm = ScriptedAdapter(Session(steps=steps))
    sandbox = FakeSandbox(reports)
    monkeypatch.setattr(launch, "AnthropicAdapter", SimpleNamespace(from_settings=lambda _: llm))
    monkeypatch.setattr(launch, "DockerSandbox", lambda: sandbox)
    return llm, sandbox


def database(folders: Folders) -> Path:
    """The database file the command writes to."""
    return folders.state / "devteam.db"


def events_of(path: Path) -> list:
    """Every event of the log, read back into its class."""
    with closing(connect(path)) as conn:
        return [read_event(event) for event in EventLog(conn).read_all()]


# Building the engine.


def test_the_database_is_a_file_in_the_state_folder(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, state_dir=tmp_path / "state")

    assert launch.database_path(settings) == tmp_path / "state" / "devteam.db"


def test_the_engine_is_built_from_the_settings(folders: Folders) -> None:
    settings = Settings(
        _env_file=None,
        anthropic_api_key="test-key-not-real",
        token_cap_per_run=12_000,
        sandbox_timeout_s=3,
        sandbox_pids=16,
    )

    engine = launch.build_engine(settings)

    assert isinstance(engine, Engine)
    assert engine._database == launch.database_path(settings)
    assert engine._database.parent.is_dir() and not engine._database.exists()
    assert isinstance(engine._client, AnthropicAdapter)
    assert engine._call_parameters == engine._client.call_parameters
    assert "token_cap" not in engine._call_parameters  # the engine adds it to every call
    assert engine._token_cap == 12_000
    assert isinstance(engine._sandbox, DockerSandbox)
    assert engine._sandbox_limits == settings.sandbox_limits()
    assert engine._sandbox_limits.timeout_s == 3 and engine._sandbox_limits.pids == 16
    assert isinstance(engine._code_author, SingleAgent)
    assert engine._code_author._templates.version == "test-stub"


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({}, "ANTHROPIC_API_KEY is not set"),
        ({"provider": "gemini", "gemini_api_key": "key"}, "DEVTEAM_PROVIDER=anthropic"),
    ],
)
def test_an_unusable_provider_is_refused_before_the_state_folder_is_made(
    folders: Folders, values: dict, message: str
) -> None:
    with pytest.raises(SettingsError, match=message):
        launch.build_engine(Settings(_env_file=None, **values))

    assert not folders.state.exists()


# The command, end to end.


def test_devteam_run_runs_single_oneshot_end_to_end(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm, sandbox = use_scripted_parts(
        monkeypatch, [step(CodeRevision(code=CODE).model_dump_json())], [LOADED]
    )

    exit_code = cli.main(["run", "--variant", "single-oneshot", "--task", "17"])

    events = events_of(database(folders))
    run_id = events[0].ids.run_id
    assert exit_code == 0
    assert f"run {run_id}: run_ready_for_review" in capsys.readouterr().out
    assert [event.event_type for event in events] == [
        "task_submitted",
        "revision_created",
        "load_checked",
        "run_ready_for_review",
    ]
    assert (events[0].variant, events[0].mode, events[0].ids.task_id) == (
        "single-oneshot",
        "benchmark",
        "17",
    )
    with closing(connect(database(folders))) as conn:
        [call] = read_calls(conn, run_id)
        code = ArtifactStore(conn).get_text(events[1].code_hash)
    # One call through the gateway, with the template version and the settings' cap.
    assert (call.request.role, call.request.call_kind) == ("single", "code")
    assert call.request.prompt_version == "test-stub"
    assert call.parameters == {**PARAMETERS, "token_cap": 30_000}
    assert call.request.parts[0] == RequestPart(origin="task_field", text=TASK.text)
    assert events[1].llm_call_id == call.call_id
    assert len(llm.counted) == 1  # the gateway counted the input before the call
    # One revision, loaded in the sandbox with no test and the limits of the settings.
    assert code == CODE
    assert sandbox.calls == [SandboxCall(code=CODE, tests=(), limits=Settings().sandbox_limits())]
    # The prompt holds the task as agents see it, without the task ID.
    assert "17" not in "".join(part.text for part in call.request.parts)


def test_a_run_that_ends_as_failed_is_a_result(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    use_scripted_parts(monkeypatch, [step("not json"), step("still not", "repair")], [])

    exit_code = cli.main(["run", "--task", "17"])

    assert exit_code == 0
    assert ": run_failed (database " in capsys.readouterr().out


def test_an_interrupted_run_prints_its_run_id(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    use_scripted_parts(
        monkeypatch, [SessionStep(role="single", call_kind="code", error="fatal")], []
    )

    exit_code = cli.main(["run", "--task", "17"])

    [submitted] = events_of(database(folders))
    error = capsys.readouterr().err
    assert exit_code == 1
    assert f"devteam run: run {submitted.ids.run_id} stopped without a final event" in error
    assert "Cause: ProviderError: scripted fatal error" in error
    assert "Traceback" not in error


# Refused before the run: nothing written, no provider called.


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--variant", "single-iter"], "single-iter needs the loop, which arrives with B-22"),
        (["--variant", "team"], "team needs the loop, which arrives with B-22"),
        (["--variant", "no-such-variant"], "unknown variant 'no-such-variant'"),
    ],
)
def test_a_variant_that_cannot_run_is_refused_with_a_message(
    folders: Folders,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    argv: list[str],
    message: str,
) -> None:
    llm, _ = use_scripted_parts(monkeypatch, [], [])

    exit_code = cli.main(["run", "--task", "17", *argv])

    assert_refused(exit_code, capsys, message, folders, llm)


def test_a_task_without_a_public_record_is_refused_with_a_message(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm, _ = use_scripted_parts(monkeypatch, [], [])

    exit_code = cli.main(["run", "--task", "99"])

    assert_refused(exit_code, capsys, "no public record for task 99", folders, llm)


def test_a_record_that_cannot_be_read_is_refused_with_a_message(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm, _ = use_scripted_parts(monkeypatch, [], [])
    (folders.public / "18.json").mkdir()

    exit_code = cli.main(["run", "--task", "18"])

    assert_refused(exit_code, capsys, "18.json", folders, llm)


def test_a_state_folder_that_cannot_be_made_is_refused_with_a_message(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm, _ = use_scripted_parts(monkeypatch, [], [])
    blocker = folders.state.parent / "a-file"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(blocker / "var"))

    exit_code = cli.main(["run", "--task", "17"])

    assert_refused(exit_code, capsys, "a-file", folders, llm)


def test_without_templates_the_command_is_refused_before_any_run_or_provider_call(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm, _ = use_scripted_parts(monkeypatch, [], [])
    (folders.prompts / "VERSION").unlink()

    exit_code = cli.main(["run", "--task", "17"])

    message = "written only after the task lists are frozen (backlog B-09)"
    assert_refused(exit_code, capsys, message, folders, llm)


def test_a_missing_key_is_refused_with_a_message(
    folders: Folders, capsys: pytest.CaptureFixture
) -> None:
    # The real adapter: it is built without any call, and refuses an empty key.
    exit_code = cli.main(["run", "--task", "17"])

    assert_refused(exit_code, capsys, "ANTHROPIC_API_KEY is not set", folders, None)


def test_a_per_role_model_breaks_benchmark_mode_and_is_refused(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm, _ = use_scripted_parts(monkeypatch, [], [])
    monkeypatch.setenv("DEVTEAM_MODEL_CODER", "another-model")

    exit_code = cli.main(["run", "--task", "17"])

    assert_refused(exit_code, capsys, "unset DEVTEAM_MODEL_CODER", folders, llm)


# Only dev tasks run (#76). Task 17 has a public record, and the model and the sandbox
# are scripted for a run that succeeds, so the lists are the only reason for a refusal.


def test_a_dev_task_runs(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm = use_a_run_that_would_succeed(monkeypatch)

    exit_code = cli.main(["run", "--task", "17"])

    events = events_of(database(folders))
    assert exit_code == 0
    assert events[0].ids.task_id == "17"
    assert events[-1].event_type == "run_ready_for_review"
    assert f"run {events[0].ids.run_id}: run_ready_for_review" in capsys.readouterr().out
    assert len(llm.calls) == 1


@pytest.mark.parametrize("list_name", ["heldout_100", "extension"])
def test_a_held_out_or_extension_task_is_refused_with_the_name_of_its_list(
    folders: Folders,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    list_name: str,
) -> None:
    llm = use_a_run_that_would_succeed(monkeypatch)
    write_lists(folders, **{"dev": [18, 99], list_name: [17]})

    exit_code = cli.main(["run", "--task", "17"])

    message = f"task 17 is in splits/{list_name}.txt. {DEV_TASKS_ONLY}"
    assert_refused(exit_code, capsys, message, folders, llm)


def test_a_task_in_no_list_is_refused(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm = use_a_run_that_would_succeed(monkeypatch)
    write_lists(folders, dev=[18, 99])

    exit_code = cli.main(["run", "--task", "17"])

    message = f"task 17 is in none of the lists in splits/. {DEV_TASKS_ONLY}"
    assert_refused(exit_code, capsys, message, folders, llm)


@pytest.mark.parametrize("list_name", ["heldout_100", "extension"])
def test_a_task_that_is_also_in_another_list_is_refused(
    folders: Folders,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    list_name: str,
) -> None:
    # Damaged lists: the freeze never puts a task into two of them.
    llm = use_a_run_that_would_succeed(monkeypatch)
    write_lists(folders, **{list_name: [17]})

    exit_code = cli.main(["run", "--task", "17"])

    assert_refused(exit_code, capsys, f"task 17 is in splits/{list_name}.txt", folders, llm)


def test_the_lists_are_checked_before_the_public_record_is_read(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm, _ = use_scripted_parts(monkeypatch, [], [])

    exit_code = cli.main(["run", "--task", "2001"])  # held-out, and it has no public record

    # The one message is about the list, not "no public record for task 2001".
    assert_refused(exit_code, capsys, "task 2001 is in splits/heldout_100.txt", folders, llm)


def test_the_lists_are_read_through_the_public_module_only(
    folders: Folders, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_a_run_that_would_succeed(monkeypatch)
    for path in folders.splits.iterdir():
        path.unlink()  # no list file anywhere: the lists can only come from the loader
    asked = []

    def load_task_ids(name: str) -> list[int]:
        asked.append(name)
        return LISTS[name]

    assert launch.load_task_ids is public.load_task_ids
    monkeypatch.setattr(launch, "load_task_ids", load_task_ids)

    exit_code = cli.main(["run", "--task", "17"])

    assert exit_code == 0
    assert sorted(asked) == ["dev", "extension", "heldout_100"]
    # The freeze module is on the scoring side: the command never loads it.
    assert scoring_modules_in(sys.modules) == []


def test_before_the_lists_are_frozen_every_task_is_refused(
    folders: Folders, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    llm = use_a_run_that_would_succeed(monkeypatch)
    for path in folders.splits.iterdir():
        path.unlink()

    exit_code = cli.main(["run", "--task", "17"])

    message = (
        "cannot check task 17 against splits/dev.txt: there is no list dev.txt in splits/ "
        "yet; the lists are frozen by B-09"
    )
    assert_refused(exit_code, capsys, message, folders, llm)


@pytest.mark.parametrize("list_name", ["dev", "heldout_100", "extension"])
def test_a_missing_list_refuses_a_dev_task(
    folders: Folders,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    list_name: str,
) -> None:
    llm = use_a_run_that_would_succeed(monkeypatch)
    (folders.splits / f"{list_name}.txt").unlink()

    exit_code = cli.main(["run", "--task", "17"])

    message = (
        f"cannot check task 17 against splits/{list_name}.txt: "
        f"there is no list {list_name}.txt in splits/ yet"
    )
    assert_refused(exit_code, capsys, message, folders, llm)


@pytest.mark.parametrize("list_name", ["dev", "heldout_100", "extension"])
@pytest.mark.parametrize(
    "content",
    [b"17\nseventeen\n", b"17\n\xff\n", None],
    ids=["not a number", "not UTF-8", "a folder"],
)
def test_a_list_that_cannot_be_read_refuses_a_dev_task(
    folders: Folders,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    list_name: str,
    content: bytes | None,
) -> None:
    llm = use_a_run_that_would_succeed(monkeypatch)
    path = folders.splits / f"{list_name}.txt"
    path.unlink()
    if content is None:
        path.mkdir()
    else:
        path.write_bytes(content)

    exit_code = cli.main(["run", "--task", "17"])

    message = f"cannot check task 17 against splits/{list_name}.txt: "
    assert_refused(exit_code, capsys, message, folders, llm)


def assert_refused(
    exit_code: int,
    capsys: pytest.CaptureFixture,
    message: str,
    folders: Folders,
    llm: ScriptedLLM | None,
) -> None:
    """The command failed with one message, wrote nothing and called no provider."""
    captured = capsys.readouterr()
    assert exit_code == 1
    assert captured.err.startswith("devteam run: ")
    assert message in captured.err
    assert "Traceback" not in captured.err
    assert captured.out == ""
    assert not folders.state.exists()
    if llm is not None:
        assert (llm.counted, llm.calls) == ([], [])
