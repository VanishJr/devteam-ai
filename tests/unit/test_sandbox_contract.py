"""`SandboxLimits`, the `Sandbox` protocol and `FakeSandbox` are usable in tests."""

import dataclasses
import inspect

import pytest

from devteam.domain.models import ExecutionReport, TestCase
from devteam.sandbox.base import Sandbox, SandboxLimits
from devteam.sandbox.fake import FakeSandbox


def report(end_reason: str = "completed") -> ExecutionReport:
    return ExecutionReport(
        load_error=None, results=[], end_reason=end_reason, duration_s=0.1, image="fake"
    )


def test_sandbox_limits_have_the_defaults_of_the_contract() -> None:
    limits = SandboxLimits()

    assert dataclasses.asdict(limits) == {
        "timeout_s": 10,
        "memory_mb": 256,
        "cpus": 1,
        "pids": 64,
        "scratch_mb": 16,
        "output_mb": 1,
    }


def test_sandbox_limits_are_immutable() -> None:
    limits = SandboxLimits()

    with pytest.raises(dataclasses.FrozenInstanceError):
        limits.timeout_s = 600


@pytest.mark.parametrize(
    "limit",
    [
        {"timeout_s": 0},
        {"memory_mb": 0},
        {"cpus": 0},
        {"pids": -1},
        {"scratch_mb": 0},
        {"output_mb": -1},
        {"timeout_s": float("inf")},
        {"timeout_s": float("nan")},
        {"cpus": float("inf")},
    ],
)
def test_sandbox_limits_reject_values_that_would_switch_a_limit_off(
    limit: dict[str, float],
) -> None:
    with pytest.raises(ValueError, match="finite number greater than 0"):
        SandboxLimits(**limit)


def test_fake_sandbox_has_the_signature_of_the_protocol() -> None:
    assert inspect.signature(FakeSandbox.execute) == inspect.signature(Sandbox.execute)


def test_fake_sandbox_returns_scripted_reports_in_order() -> None:
    first, second = report("completed"), report("timeout")
    sandbox: Sandbox = FakeSandbox([first, second])

    assert sandbox.execute("code 1", [], SandboxLimits()) is first
    assert sandbox.execute("code 2", [], SandboxLimits()) is second


def test_fake_sandbox_records_what_it_was_asked_to_execute() -> None:
    sandbox = FakeSandbox([report()])
    case = TestCase(test_id="t1", source="assert add(1, 2) == 3")
    limits = SandboxLimits(timeout_s=60)

    sandbox.execute("def add(a, b): return a + b", [case], limits)

    assert len(sandbox.calls) == 1
    assert sandbox.calls[0].code == "def add(a, b): return a + b"
    assert sandbox.calls[0].tests == (case,)
    assert sandbox.calls[0].limits == limits


def test_fake_sandbox_never_runs_the_code() -> None:
    sandbox = FakeSandbox([report()])

    # If the fake ran this on the host, the test would fail with the RuntimeError.
    result = sandbox.execute("raise RuntimeError('executed on the host')", [], SandboxLimits())

    assert result.end_reason == "completed"


def test_fake_sandbox_fails_loudly_when_the_script_runs_out() -> None:
    sandbox = FakeSandbox([report()])
    sandbox.execute("code", [], SandboxLimits())

    with pytest.raises(RuntimeError, match="1 scripted report"):
        sandbox.execute("code", [], SandboxLimits())
