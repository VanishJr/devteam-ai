"""B-06: the parts of the Docker sandbox that need no Docker.

The command line must carry every limit, and the report must give each test exactly one
result, whatever way the execution ended. Nothing here runs code or starts a container.
"""

import inspect

import pytest

from devteam.domain.models import TestCase
from devteam.sandbox.base import Sandbox, SandboxLimits
from devteam.sandbox.docker_runner import (
    DockerSandbox,
    build_report,
    docker_run_command,
    parse_events,
)

TESTS = [TestCase(test_id=name, source="pass") for name in ("t1", "t2", "t3")]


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
