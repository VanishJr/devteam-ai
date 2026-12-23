"""Run the one-shot agent on five dev tasks and print the scores (`devteam demo`).

The command starts three `devteam` commands, one after the other:

1. `devteam eval`: `single-oneshot` on the first five tasks of the dev list, one repetition.
   These are paid model calls; `eval` prints the most they can cost before the first one.
2. `devteam score`: the code of that sweep against the hidden tests, in the sandbox.
3. `devteam report`: pass rate, tokens and USD of that sweep.

Each is a process of its own, as if typed by hand, because a process that runs agents may
never load scoring code (docs/protocol.md, section 9; the engine checks it). This module
imports neither side. The only thing it hands on is the sweep id, which it reads from the
output of `eval`.

A step that fails ends the command with the exit code of that step. Ctrl-C reaches the
running step, which stops in its own way; this process waits for it, starts no further step
and ends with 130. Once there is a sweep, the commands that are left are printed in both
cases, so nothing has to run twice.

Requirements (docs/requirements.md): R4, R6.
"""

import os
import re
import signal
import subprocess
import sys
from collections.abc import Sequence

EVAL = "eval --list dev --limit 5 --variants single-oneshot --repetitions 1".split()
DEVTEAM = (sys.executable, "-m", "devteam.cli")  # the `devteam` command of this Python
SWEEP_ID = re.compile(r"\bsweep-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\b")
EXIT_STOPPED_BY_USER = 130


def demo_command(devteam: Sequence[str] = DEVTEAM) -> int:
    """Run `devteam demo` and return its exit code. `devteam` is replaced in tests only."""
    interrupted = False

    def note_ctrl_c(*_: object) -> None:
        nonlocal interrupted
        interrupted = True

    # A handler, not SIG_IGN: a child would inherit SIG_IGN and not react to Ctrl-C itself.
    previous = signal.signal(signal.SIGINT, note_ctrl_c)
    try:
        exit_code, output = _run_step(devteam, EVAL)
        found = SWEEP_ID.search(output)
        if found is None:  # refused or stopped before a sweep began; `eval` has said why
            if exit_code == 0:
                return _fail("`devteam eval` named no sweep")
            return EXIT_STOPPED_BY_USER if interrupted else exit_code
        sweep = found.group()
        left = [
            ("eval", "--resume", sweep),
            ("score", "--sweep", sweep),
            ("report", "--sweep", sweep),
        ]
        if exit_code == 0:  # the sweep is closed, so there is nothing to resume
            left.pop(0)
        while left and exit_code == 0 and not interrupted:
            exit_code, _ = _run_step(devteam, left[0])
            if exit_code == 0:
                left.pop(0)
    finally:
        signal.signal(signal.SIGINT, previous)
    if not left:
        return 0
    commands = "".join(f"\n  uv run devteam {' '.join(step)}" for step in left)
    print(f"devteam demo: stopped. Still to run, in this order:{commands}", file=sys.stderr)
    return EXIT_STOPPED_BY_USER if interrupted else exit_code


def _run_step(devteam: Sequence[str], arguments: Sequence[str]) -> tuple[int, str]:
    """Run one `devteam` command, show its output as it comes, return exit code and output.

    A step ended by a signal gets 128 plus the signal number, as in a shell. The output is
    UTF-8 on every OS: a Windows pipe would otherwise not carry every path that `eval` prints.
    """
    print(f"$ devteam {' '.join(arguments)}", flush=True)
    lines = []
    with subprocess.Popen(  # noqa: S603 - our own command, no shell
        [*devteam, *arguments],
        stdout=subprocess.PIPE,
        encoding="utf-8",
        env=os.environ | {"PYTHONIOENCODING": "utf-8"},
    ) as process:
        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="", flush=True)
            lines.append(line)
    exit_code = process.returncode
    if exit_code < 0:  # ended by a signal
        exit_code = 128 - exit_code
    return exit_code, "".join(lines)


def _fail(message: str) -> int:
    """Print why the command stops and return exit code 1."""
    print(f"devteam demo: {message}", file=sys.stderr)
    return 1
