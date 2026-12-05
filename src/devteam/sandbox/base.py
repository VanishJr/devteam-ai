"""Sandbox protocol and resource limits.

One execution is one run of a test suite against one code revision. The result types
(TestResult, ExecutionReport) live in `devteam.domain`.

`DockerSandbox` (docker_runner.py) and `FakeSandbox` (fake.py) implement the protocol.
The sandbox knows nothing about MBPP: rules about hidden tests stay in `devteam.scoring`.

Requirements (docs/requirements.md): F5, N1, N2.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from devteam.domain.models import ExecutionReport, TestCase


@dataclass(frozen=True)
class SandboxLimits:
    """Resource limits of one execution.

    The defaults match `.env.example`. B-03 later builds the limits from the settings;
    scoring passes its own `timeout_s`. Every limit must be a finite number greater than
    zero, because Docker reads a zero or negative value as "no limit".
    """

    timeout_s: float = 10  # wall clock for the whole execution
    memory_mb: int = 256
    cpus: float = 1
    pids: int = 64
    scratch_mb: int = 16
    output_mb: int = 1

    def __post_init__(self) -> None:
        """Reject a limit that is zero, negative, infinite or not a number."""
        for name, value in vars(self).items():
            if not 0 < value < math.inf:
                raise ValueError(
                    f"sandbox limit {name} must be a finite number greater than 0, got {value}"
                )


class Sandbox(Protocol):
    """Anything that can run tests against code in isolation."""

    def execute(
        self, code: str, tests: Sequence[TestCase], limits: SandboxLimits
    ) -> ExecutionReport:
        """Load `code`, run `tests` in order and report one result per test.

        With an empty test list the execution only loads the code. A timeout marks the
        running test `timeout` and every later test `not_run`.
        """
        ...
