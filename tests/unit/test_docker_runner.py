"""B-06: the parts of the Docker sandbox that need no Docker.

The command line must carry every limit, and the report must give each test exactly one
result, whatever way the execution ended. Nothing here runs code or starts a container:
where `execute` itself is tested, Docker's answers are scripted (`ScriptedDocker`).
"""

import ast
import inspect
import io
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from devteam.domain.models import MAX_MESSAGE_CHARS, ExecutionReport, TestCase
from devteam.sandbox import docker_runner
from devteam.sandbox.base import Sandbox, SandboxLimits
from devteam.sandbox.docker_runner import (
    IMAGE_DIR,
    DockerSandbox,
    SandboxUnavailable,
    build_command,
    build_report,
    docker_run_command,
    parse_events,
)

TESTS = [TestCase(test_id=name, source="pass") for name in ("t1", "t2", "t3")]
IMAGE_ID = "sha256:" + "a" * 64
OTHER_ID = "sha256:" + "b" * 64


def result_event(test_id: str, outcome: str = "pass", **changes) -> dict:
    event = {
        "event": "result",
        "test_id": test_id,
        "outcome": outcome,
        "message": "",
        "stdout": "",
        "truncated": False,
        "duration_s": 0.01,
    }
    return event | changes


def report_for(events: list[dict], end_reason: str, exit_code: int | None = 0):
    return build_report(
        TESTS,
        events,
        end_reason,
        exit_code=exit_code,
        timeout_s=10,
        duration_s=1.5,
        image="devteam-sandbox:1@sha256:abc",
    )


def outcomes(report) -> list[str]:
    return [result.outcome for result in report.results]


class FinishedProcess:
    """Stands in for the `docker run` client after a run that loaded the code and ended."""

    def __init__(self) -> None:
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(b'{"event": "started"}\n{"event": "loaded"}\n{"event": "done"}\n')
        self.stderr = io.BytesIO()
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        self.killed = True


class ScriptedDocker(DockerSandbox):
    """A DockerSandbox that starts nothing: Docker's answers are scripted, its calls kept.

    Each keyword names a docker subcommand (`image_inspect`, `image_ls`, `inspect`, `rm`,
    `ps`, ...) and gives its exit code, stdout and stderr, or an exception to raise. By
    default the tag names IMAGE_ID, and the container ran, ended and is removed.
    """

    def __init__(self, **answers: tuple[int, str, str] | BaseException) -> None:
        super().__init__()
        self.answers = {
            "image_inspect": (0, f"{IMAGE_ID}\n", ""),
            "image_ls": (0, f"{OTHER_ID}\n{IMAGE_ID}\n", ""),
            "inspect": (0, '{"ExitCode": 0, "OOMKilled": false}', ""),
            "rm": (0, "", ""),
            "ps": (0, "", ""),
        } | answers
        self.process = FinishedProcess()
        self.calls: list[tuple[str, ...]] = []
        self.run_commands: list[list[str]] = []

    def _start(self, command: list[str]) -> FinishedProcess:
        self.calls.append(tuple(command[1:3]))  # ("run", "--name=...")
        self.run_commands.append(command)
        return self.process

    def _docker(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(arguments)
        key = f"image_{arguments[1]}" if arguments[0] == "image" else arguments[0]
        answer = self.answers[key]
        if isinstance(answer, BaseException):
            raise answer
        return subprocess.CompletedProcess(arguments, *answer)

    def container_name(self) -> str:
        """The name of the container that `execute` asked Docker to run."""
        return next(call[1] for call in self.calls if call[0] == "run").removeprefix("--name=")


def test_docker_sandbox_has_the_signature_of_the_protocol() -> None:
    assert inspect.signature(DockerSandbox.execute) == inspect.signature(Sandbox.execute)


def test_the_docker_command_sets_every_isolation_flag_and_limit() -> None:
    limits = SandboxLimits(memory_mb=300, cpus=0.5, pids=50, scratch_mb=8)

    command = docker_run_command("docker", "box-1", "image:1", limits)

    assert command[:2] == ["docker", "run"]
    assert command[-1] == "image:1"
    for flag in [
        "--name=box-1",
        "--network=none",
        "--read-only",
        "--ipc=none",
        "--memory=300m",
        "--memory-swap=300m",
        "--cpus=0.5",
        "--pids-limit=50",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=10001:10001",
        "--init",
        "--pull=never",
    ]:
        assert flag in command
    assert "--tmpfs=/scratch:rw,nosuid,nodev,noexec,size=8m,mode=1777" in command
    assert not any(
        flag.startswith(("--volume", "-v", "--mount", "--privileged")) for flag in command
    )


def test_events_are_read_up_to_the_first_line_that_is_not_json() -> None:
    stream = b'{"event": "loaded"}\n{"event": "done"}\n{"event": "resu'

    assert parse_events(stream) == [{"event": "loaded"}, {"event": "done"}]


def test_a_completed_execution_keeps_every_result_in_test_order() -> None:
    events = [
        {"event": "loaded"},
        result_event("t2", "fail", message="AssertionError"),
        result_event("t1", stdout="hi\n"),
        result_event("t3", "error", message="TypeError: x"),
        {"event": "done"},
    ]

    report = report_for(events, "completed")

    assert [result.test_id for result in report.results] == ["t1", "t2", "t3"]
    assert outcomes(report) == ["pass", "fail", "error"]
    assert report.results[0].stdout == "hi\n"
    assert report.load_error is None


def test_a_timeout_marks_the_running_test_timeout_and_later_tests_not_run() -> None:
    events = [{"event": "loaded"}, result_event("t1")]

    report = report_for(events, "timeout", exit_code=137)

    assert outcomes(report) == ["pass", "timeout", "not_run"]
    assert "time limit of 10 s" in report.results[1].message


@pytest.mark.parametrize(
    ("end_reason", "words"),
    [("out_of_memory", "memory limit"), ("crashed", "exit code 137")],
)
def test_a_stop_from_outside_is_an_error_of_the_running_test(end_reason, words) -> None:
    events = [{"event": "loaded"}, result_event("t1")]

    report = report_for(events, end_reason, exit_code=137)

    assert outcomes(report) == ["pass", "error", "not_run"]
    assert words in report.results[1].message


def test_after_the_output_limit_the_remaining_tests_are_not_run() -> None:
    events = [
        {"event": "loaded"},
        result_event("t1", "error", message="OutputLimitExceeded: ...", truncated=True),
        {"event": "output_limit"},
    ]

    report = report_for(events, "output_limit")

    assert outcomes(report) == ["error", "not_run", "not_run"]
    assert report.results[0].truncated


def test_an_output_flood_beyond_the_runner_marks_the_running_test_truncated() -> None:
    report = report_for([{"event": "loaded"}], "output_limit", exit_code=137)

    assert outcomes(report) == ["error", "not_run", "not_run"]
    assert report.results[0].truncated


def test_code_that_does_not_load_runs_no_test() -> None:
    events = [{"event": "load_error", "message": "SyntaxError: bad"}, {"event": "done"}]

    report = report_for(events, "completed")

    assert report.load_error == "SyntaxError: bad"
    assert outcomes(report) == ["not_run", "not_run", "not_run"]


def test_a_timeout_while_loading_is_a_load_error() -> None:
    report = report_for([], "timeout", exit_code=137)

    assert report.load_error == "the code did not finish loading within the time limit of 10 s"
    assert outcomes(report) == ["not_run", "not_run", "not_run"]


def test_a_malformed_result_event_counts_as_no_result() -> None:
    events = [{"event": "loaded"}, {"event": "result", "test_id": "t1", "outcome": "great"}]

    report = report_for(events, "crashed", exit_code=1)

    assert outcomes(report) == ["error", "not_run", "not_run"]


def test_with_no_tests_an_execution_only_loads_the_code() -> None:
    report = build_report(
        [],
        [{"event": "loaded"}, {"event": "done"}],
        "completed",
        exit_code=0,
        timeout_s=10,
        duration_s=0.5,
        image="devteam-sandbox:1@sha256:abc",
    )

    assert report.results == []
    assert report.load_error is None


def test_the_runner_message_limit_equals_the_report_limit() -> None:
    # The runner cannot import the constant, so its value is read from the source text.
    tree = ast.parse((IMAGE_DIR / "runner.py").read_text(encoding="utf-8"))
    values = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and [getattr(target, "id", None) for target in node.targets] == ["MAX_MESSAGE_CHARS"]
        and isinstance(node.value, ast.Constant)
    ]

    assert values == [MAX_MESSAGE_CHARS]


def test_lone_surrogates_in_a_result_from_the_container_do_not_stop_the_report_being_saved():
    stream = (
        b'{"event": "loaded"}\n'
        b'{"event": "result", "test_id": "t1", "outcome": "error",'
        b' "message": "ValueError: \\ud800", "stdout": "\\udcff\\n",'
        b' "truncated": false, "duration_s": 0.01}\n'
        b'{"event": "done"}\n'
    )

    report = report_for(parse_events(stream), "completed")

    assert ExecutionReport.model_validate_json(report.model_dump_json()) == report
    assert (report.results[0].message, report.results[0].stdout) == ("ValueError: ?", "?\n")


def test_a_lone_surrogate_in_a_load_error_does_not_stop_the_report_being_saved() -> None:
    stream = b'{"event": "load_error", "message": "SyntaxError: \\udcff"}\n{"event": "done"}\n'

    report = report_for(parse_events(stream), "completed")

    assert ExecutionReport.model_validate_json(report.model_dump_json()) == report
    assert report.load_error == "SyntaxError: ?"


def test_two_tests_with_the_same_test_id_are_rejected_before_docker_is_called() -> None:
    docker = ScriptedDocker()
    tests = [TestCase(test_id="t", source="pass"), TestCase(test_id="t", source="assert False")]

    with pytest.raises(ValueError, match="'t'"):
        docker.execute("", tests, SandboxLimits())

    assert docker.calls == []


@pytest.mark.parametrize("error", [RuntimeError("can't start new thread"), KeyboardInterrupt()])
def test_the_container_is_removed_when_the_execution_breaks_off_after_docker_run(
    monkeypatch, error
) -> None:
    def fail(thread) -> None:
        raise error

    monkeypatch.setattr(docker_runner._StreamReader, "start", fail)
    docker = ScriptedDocker()

    with pytest.raises(type(error)):
        docker.execute("", TESTS, SandboxLimits())

    assert docker.process.killed
    assert ("rm", "--force", docker.container_name()) in docker.calls


REMOVAL_FAILS = {
    "rm": (1, "", "Error response from daemon: could not remove"),
    "ps": (0, "0123456789ab\n", ""),  # the container is still listed
}


def test_a_failed_removal_raises_instead_of_returning_a_report() -> None:
    docker = ScriptedDocker(**REMOVAL_FAILS)

    with pytest.raises(SandboxUnavailable, match="docker rm --force devteam-sandbox-"):
        docker.execute("", TESTS, SandboxLimits())


def test_a_failed_removal_after_an_error_is_noted_without_replacing_the_error(monkeypatch):
    def fail(thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(docker_runner._StreamReader, "start", fail)
    docker = ScriptedDocker(**REMOVAL_FAILS)

    with pytest.raises(RuntimeError, match="can't start new thread") as raised:
        docker.execute("", TESTS, SandboxLimits())

    assert raised.type is RuntimeError  # not SandboxUnavailable, which is a RuntimeError too
    assert any(docker.container_name() in note for note in raised.value.__notes__)


def test_ctrl_c_during_the_removal_is_raised_with_a_note_naming_the_container() -> None:
    docker = ScriptedDocker(rm=KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt) as raised:
        docker.execute("", TESTS, SandboxLimits())

    assert any(docker.container_name() in note for note in raised.value.__notes__)


# `docker rm --force` succeeds for a missing container in current Docker, fails in some older.
@pytest.mark.parametrize(
    "rm", [(0, "", ""), (1, "", "Error response from daemon: No such container")]
)
def test_a_container_that_docker_never_created_is_not_reported_as_left(rm) -> None:
    docker = ScriptedDocker(inspect=(1, "", "Error: No such object"), rm=rm)

    with pytest.raises(SandboxUnavailable, match="could not start") as raised:
        docker.execute("", TESTS, SandboxLimits())

    assert "removed" not in str(raised.value)
    assert not getattr(raised.value, "__notes__", [])


@pytest.mark.parametrize(
    ("stderr", "state", "words"),
    [
        (b"docker: failed to create task", {"Status": "created"}, "docker: failed to create task"),
        (b"exec python failed", {"Status": "exited"}, "exec python failed"),
        (b"", {"Status": "exited"}, "the runner reported no start; .* build the image again"),
    ],
    ids=["container not started", "program not started", "no message"],
)
def test_an_execution_whose_runner_never_started_gives_no_report(stderr, state, words) -> None:
    # The code did not run, so this must not count as a failure of the code.
    docker = ScriptedDocker(inspect=(0, json.dumps({"ExitCode": 127} | state), ""))
    docker.process.stdout = io.BytesIO()
    docker.process.stderr = io.BytesIO(stderr)

    with pytest.raises(SandboxUnavailable, match=f"could not start the sandbox: {words}"):
        docker.execute("", TESTS, SandboxLimits())

    assert ("rm", "--force", docker.container_name()) in docker.calls


def test_a_time_limit_that_passes_before_the_runner_starts_is_no_result(monkeypatch) -> None:
    docker = ScriptedDocker(kill=(0, "", ""))
    docker.process.stdout = io.BytesIO()
    waits = iter([subprocess.TimeoutExpired("docker", 10), 0])

    def wait(timeout: float | None = None) -> int:
        answer = next(waits, 0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(docker.process, "wait", wait)

    with pytest.raises(SandboxUnavailable, match="limit of 10 s passed before the runner started"):
        docker.execute("", TESTS, SandboxLimits())


def test_an_error_while_reading_the_events_keeps_the_removal_warning(monkeypatch) -> None:
    def fail(stream: bytes) -> list[dict]:
        raise RuntimeError("cannot read the events")

    monkeypatch.setattr(docker_runner, "parse_events", fail)
    docker = ScriptedDocker(**REMOVAL_FAILS)

    with pytest.raises(RuntimeError, match="cannot read the events") as raised:
        docker.execute("", TESTS, SandboxLimits())

    assert any(docker.container_name() in note for note in raised.value.__notes__)


@pytest.mark.parametrize(
    ("exit_code", "oom_killed", "end_reason"),
    [
        (137, True, "out_of_memory"),
        (137, False, "out_of_memory"),
        (139, False, "crashed"),
        (0, False, "crashed"),
    ],
    ids=["killed, marked by Docker", "killed, not marked", "segmentation fault", "early exit"],
)
def test_a_kill_that_the_host_did_not_send_is_the_memory_limit(
    exit_code, oom_killed, end_reason
) -> None:
    # Docker learns about the memory limit in an event of its own, which can come too late.
    state = {"Status": "exited", "ExitCode": exit_code, "OOMKilled": oom_killed}
    docker = ScriptedDocker(inspect=(0, json.dumps(state), ""))
    docker.process.stdout = io.BytesIO(b'{"event": "started"}\n{"event": "loaded"}\n')

    report = docker.execute("", TESTS, SandboxLimits())

    assert report.end_reason == end_reason
    assert outcomes(report) == ["error", "not_run", "not_run"]


def test_a_kill_for_too_much_output_stays_the_output_limit() -> None:
    state = {"Status": "exited", "ExitCode": 137, "OOMKilled": False}
    docker = ScriptedDocker(inspect=(0, json.dumps(state), ""), kill=(0, "", ""))
    limit = docker_runner.STREAM_FACTOR * 1024 * 1024 + docker_runner.STREAM_EXTRA_BYTES
    events = b'{"event": "started"}\n{"event": "loaded"}\n'
    docker.process.stdout = io.BytesIO(events + b"x" * limit)

    report = docker.execute("", TESTS, SandboxLimits(output_mb=1))

    assert ("kill", docker.container_name()) in docker.calls
    assert report.end_reason == "output_limit"


def test_a_kill_at_the_time_limit_stays_a_timeout(monkeypatch) -> None:
    state = {"Status": "exited", "ExitCode": 137, "OOMKilled": False}
    docker = ScriptedDocker(inspect=(0, json.dumps(state), ""), kill=(0, "", ""))
    docker.process.stdout = io.BytesIO(b'{"event": "started"}\n{"event": "loaded"}\n')
    waits = iter([subprocess.TimeoutExpired("docker", 10)])

    def wait(timeout: float | None = None) -> int:
        for error in waits:
            raise error
        return 137

    monkeypatch.setattr(docker.process, "wait", wait)

    report = docker.execute("", TESTS, SandboxLimits())

    assert report.end_reason == "timeout"
    assert outcomes(report) == ["timeout", "not_run", "not_run"]


def test_code_that_ends_the_process_while_loading_is_still_a_result() -> None:
    # The runner had started, so the early end comes from the code.
    docker = ScriptedDocker()
    docker.process.stdout = io.BytesIO(b'{"event": "started"}\n')

    report = docker.execute("", TESTS, SandboxLimits())

    assert report.end_reason == "crashed"
    assert report.load_error is not None
    assert outcomes(report) == ["not_run", "not_run", "not_run"]


def test_when_docker_stops_answering_the_start_error_carries_the_removal_warning() -> None:
    gone = (1, "", "Cannot connect to the Docker daemon")
    docker = ScriptedDocker(inspect=gone, rm=gone, ps=gone)

    with pytest.raises(SandboxUnavailable, match="could not start") as raised:
        docker.execute("", TESTS, SandboxLimits())

    assert any("may not have been removed" in note for note in raised.value.__notes__)


# --- The image: one sandbox starts every container from one image ID ---


def test_every_container_starts_from_the_image_id_not_the_tag() -> None:
    docker = ScriptedDocker()

    report = docker.execute("", TESTS, SandboxLimits())

    assert docker.run_commands[0][-1] == IMAGE_ID
    assert docker.image not in docker.run_commands[0]
    assert report.image == f"{docker_runner.DEFAULT_IMAGE}@{IMAGE_ID}"


def test_a_tag_moved_after_the_first_execution_does_not_change_the_image() -> None:
    docker = ScriptedDocker()
    first = docker.execute("", TESTS, SandboxLimits())
    docker.answers["image_inspect"] = (0, f"{OTHER_ID}\n", "")  # the tag names another image
    docker.process = FinishedProcess()

    second = docker.execute("", TESTS, SandboxLimits())

    assert [command[-1] for command in docker.run_commands] == [IMAGE_ID, IMAGE_ID]
    assert second.image == first.image == docker.image_ref()
    assert [call for call in docker.calls if call[0] == "image"] == [
        ("image", "inspect", "--format", "{{.Id}}", docker.image)
    ]


class SlowMovingTag(ScriptedDocker):
    """Docker takes a while to answer which image the tag names, and each answer is new.

    Every `docker run` gets a process of its own, so executions can run in parallel.
    """

    def _start(self, command: list[str]) -> FinishedProcess:
        self.run_commands.append(command)
        return FinishedProcess()

    def _docker(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        if arguments[:2] != ("image", "inspect"):
            return super()._docker(*arguments)
        time.sleep(0.05)  # the other threads arrive while this one waits
        self.calls.append(arguments)
        answer = f"sha256:{self.calls.count(arguments):064x}\n"
        return subprocess.CompletedProcess(arguments, 0, answer, "")


def test_parallel_first_executions_ask_docker_once_and_share_one_image() -> None:
    docker = SlowMovingTag()

    with ThreadPoolExecutor(max_workers=8) as pool:
        reports = list(pool.map(lambda _: docker.execute("", TESTS, SandboxLimits()), range(8)))

    assert len({command[-1] for command in docker.run_commands}) == 1
    assert len(docker.run_commands) == 8
    assert {report.image for report in reports} == {f"{docker.image}@{docker.run_commands[0][-1]}"}
    assert sum(call[:2] == ("image", "inspect") for call in docker.calls) == 1


@pytest.mark.parametrize("answer", ["", "sha256:abc\n", "devteam-sandbox:4\n"])
def test_an_answer_that_is_not_an_image_id_stops_before_docker_run(answer) -> None:
    docker = ScriptedDocker(image_inspect=(0, answer, ""))

    with pytest.raises(SandboxUnavailable, match="not an image ID"):
        docker.execute("", TESTS, SandboxLimits())

    assert docker.run_commands == []


def test_a_missing_image_or_a_stopped_docker_names_the_build_command() -> None:
    docker = ScriptedDocker(image_inspect=(1, "", "Error: No such image: devteam-sandbox:3"))

    with pytest.raises(
        SandboxUnavailable,
        match=f"{docker.image} was not found, or Docker is not running.*"
        + re.escape(build_command(docker.image)),
    ):
        docker.execute("", TESTS, SandboxLimits())

    assert docker.run_commands == []


def test_a_tag_that_was_missing_is_read_again_at_the_next_execution() -> None:
    docker = ScriptedDocker(image_inspect=(1, "", "Error: No such image: devteam-sandbox:3"))
    with pytest.raises(SandboxUnavailable, match="was not found"):
        docker.execute("", TESTS, SandboxLimits())
    docker.answers["image_inspect"] = (0, f"{IMAGE_ID}\n", "")  # the image is built now

    report = docker.execute("", TESTS, SandboxLimits())

    assert [command[-1] for command in docker.run_commands] == [IMAGE_ID]
    assert report.image == f"{docker.image}@{IMAGE_ID}"
    assert sum(call[:2] == ("image", "inspect") for call in docker.calls) == 2


def no_such_image(docker: ScriptedDocker, listing: tuple[int, str, str]) -> None:
    """Script a `docker run` that fails because Docker has no image with IMAGE_ID."""
    docker.process = FinishedProcess()
    docker.process.stdout = io.BytesIO()
    docker.process.stderr = io.BytesIO(f"docker: No such image: {IMAGE_ID}".encode())
    docker.answers |= {"inspect": (1, "", "Error: No such object"), "image_ls": listing}


def test_an_image_removed_after_the_first_execution_is_named_in_the_error() -> None:
    docker = ScriptedDocker()
    docker.execute("", TESTS, SandboxLimits())
    no_such_image(docker, listing=(0, f"{OTHER_ID}\n", ""))

    with pytest.raises(SandboxUnavailable) as raised:
        docker.execute("", TESTS, SandboxLimits())

    message = str(raised.value)
    assert f"the sandbox image {docker.image_ref()} was removed from Docker" in message
    assert f"a new build of the tag {docker.image}" in message
    assert message.endswith(build_command(docker.image))


@pytest.mark.parametrize(
    "listing",
    [(0, f"{IMAGE_ID}\n", ""), (1, "", "Cannot connect to the Docker daemon")],
    ids=["image still listed", "no listing"],
)
def test_a_failed_start_is_put_down_to_a_removed_image_only_if_docker_lists_it_gone(listing):
    docker = ScriptedDocker()
    no_such_image(docker, listing)

    with pytest.raises(SandboxUnavailable, match="could not start the sandbox: docker: No such"):
        docker.execute("", TESTS, SandboxLimits())


def test_the_build_command_turns_off_the_provenance_record() -> None:
    # Without it, BuildKit records the build time, and every build gets a new image ID.
    assert "--provenance=false" in build_command("devteam-sandbox:3").split()
