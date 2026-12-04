"""In-memory sandbox double for unit tests. Never executes code.

A test hands it the execution reports it should return, in order. The fake records every
call so the test can check what the engine sent to the sandbox.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from devteam.domain.models import ExecutionReport, TestCase
from devteam.sandbox.base import SandboxLimits


@dataclass(frozen=True)
class SandboxCall:
    """The arguments of one `execute` call, kept for assertions."""

    code: str
    tests: tuple[TestCase, ...]
    limits: SandboxLimits


class FakeSandbox:
    """Implements the `Sandbox` protocol by replaying scripted reports."""

    def __init__(self, reports: Sequence[ExecutionReport]) -> None:
        """Store the reports to return: the first call gets the first report."""
        self._reports = list(reports)
        self.calls: list[SandboxCall] = []

    def execute(
        self, code: str, tests: Sequence[TestCase], limits: SandboxLimits
    ) -> ExecutionReport:
        """Record the call and return the next scripted report. `code` is never run."""
        if len(self.calls) >= len(self._reports):
            raise RuntimeError(
                f"FakeSandbox has {len(self._reports)} scripted report(s) "
                f"but execute was called {len(self.calls) + 1} times"
            )
        self.calls.append(SandboxCall(code=code, tests=tuple(tests), limits=limits))
        return self._reports[len(self.calls) - 1]
