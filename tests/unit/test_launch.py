"""Building the engine from the settings and the command `devteam run` (backlog B-16).

The end-to-end tests go through `devteam.cli.main`, as a person would. The provider
adapter is replaced by the scripted LLM and the Docker sandbox by the fake sandbox: no
network, no Docker, no code is run. The templates are stubs made of placeholders only,
written to a folder of the test: no template may exist before B-09. The settings come
from environment variables set here; the `.env` file of the repository is not read.
"""

import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from devteam import cli
from devteam.agents import templates as templates_module
from devteam.agents.single import SingleAgent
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


def step(text: str, call_kind: str = "code") -> SessionStep:
    """A scripted answer of the single agent's model."""
    usage = TokenUsage(input_tokens=300, output_tokens=100)
    return SessionStep(role="single", call_kind=call_kind, text=text, usage=usage)


class ScriptedAdapter(ScriptedLLM):
    """The scripted LLM with the `call_parameters` that an adapter has."""

    call_parameters = PARAMETERS


class Folders(SimpleNamespace):
    """The folders a test runs in: state, public data and prompts."""

    state: Path
    public: Path
    prompts: Path


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Folders:
    """Settings from the environment only, a public record of task 17 and stub templates.

    Every DEVTEAM_ variable and provider key of the shell is removed first, so the test
    sees the defaults of `Settings` plus what it sets itself.
    """
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for name in list(os.environ):
        if name.startswith("DEVTEAM_") or name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name)
    found = Folders(state=tmp_path / "var", public=tmp_path / "public", prompts=tmp_path / "p")
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(found.state))
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(found.public))
    found.public.mkdir()
    (found.public / "17.json").write_text(TASK.model_dump_json(), encoding="utf-8")
    found.prompts.mkdir()
    (found.prompts / "VERSION").write_text("test-stub\n", encoding="utf-8")
    for kind, text in STUB_TEXTS.items():
        (found.prompts / f"{kind}.txt").write_text(text, encoding="utf-8")
    monkeypatch.setattr(templates_module, "PROMPTS_DIR", found.prompts)
    return found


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
    assert not database(folders).exists()
    if llm is not None:
        assert (llm.counted, llm.calls) == ([], [])
