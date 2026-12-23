"""Tests of `devteam demo` (backlog B-21).

A small script stands in for the `devteam` command: it notes how it was called, prints what
the test wants and ends with the exit code the test wants. So the processes, their output and
Ctrl-C are real, but there is no model call, no Docker and no hidden data.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from devteam import cli, demo

SWEEP = "sweep-20261221T153000Z-1a2b3c4d"
STAND_IN = """
import json, signal, sys, time
from pathlib import Path

folder, name = Path(sys.argv[1]), sys.argv[2]
with (folder / "calls").open("a") as calls:
    calls.write(json.dumps(sys.argv[2:]) + "\\n")
step = json.loads((folder / "plan.json").read_text()).get(name, {})
print(step.get("prints", f"output of {name}"), flush=True)
if step.get("killed"):
    signal.raise_signal(signal.SIGTERM)
if step.get("waits"):
    try:
        (folder / "waiting").touch()
        time.sleep(20)
    except KeyboardInterrupt:
        print("finished its runs", flush=True)
sys.exit(step.get("exit", 0))
"""


@pytest.fixture
def run_demo(tmp_path: Path) -> Callable[..., tuple[int, list[list[str]]]]:
    """Run the command with a stand-in; return its exit code and the calls it made."""
    script = tmp_path / "stand_in.py"
    script.write_text(STAND_IN, encoding="utf-8")

    def run(**plan: dict) -> tuple[int, list[list[str]]]:
        plan.setdefault("eval", {}).setdefault("prints", f"sweep {SWEEP}: 5 runs, at most USD 1")
        (tmp_path / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        exit_code = demo.demo_command([sys.executable, str(script), str(tmp_path)])
        calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
        return exit_code, [json.loads(call) for call in calls]

    return run


def test_it_runs_scores_and_reports_one_sweep(run_demo, capfd) -> None:
    exit_code, calls = run_demo(report={"prints": "single-oneshot 5 4 80.0%"})

    assert exit_code == 0
    assert calls == [demo.EVAL, ["score", "--sweep", SWEEP], ["report", "--sweep", SWEEP]]
    output = capfd.readouterr()
    assert "single-oneshot 5 4 80.0%" in output.out
    assert output.err == ""


def test_the_sweep_is_five_dev_tasks_once_with_the_one_shot_agent() -> None:
    args = cli.build_parser().parse_args(demo.EVAL)

    assert args.function is cli.cmd_eval
    assert (args.list, args.limit, args.variants, args.repetitions) == (
        "dev",
        5,
        ["single-oneshot"],
        1,
    )
    assert not args.official


def test_a_refused_sweep_is_not_scored(run_demo) -> None:
    exit_code, calls = run_demo(eval={"prints": "", "exit": 1})

    assert exit_code == 1
    assert len(calls) == 1


def test_a_sweep_that_stays_open_is_not_scored_and_can_be_resumed(run_demo, capfd) -> None:
    exit_code, calls = run_demo(eval={"exit": 1})

    assert exit_code == 1
    assert len(calls) == 1
    message = capfd.readouterr().err
    steps = [f"eval --resume {SWEEP}", f"score --sweep {SWEEP}", f"report --sweep {SWEEP}"]
    assert [line.strip() for line in message.splitlines()[1:]] == [
        f"uv run devteam {step}" for step in steps
    ]


def test_a_failed_scoring_stops_before_the_report(run_demo, capfd) -> None:
    exit_code, calls = run_demo(score={"exit": 3})

    assert exit_code == 3
    assert [call[0] for call in calls] == ["eval", "score"]
    message = capfd.readouterr().err
    assert "eval --resume" not in message
    assert f"uv run devteam score --sweep {SWEEP}" in message


def test_an_eval_that_names_no_sweep_is_a_failure(run_demo, capfd) -> None:
    exit_code, calls = run_demo(eval={"prints": "done"})

    assert exit_code == 1
    assert len(calls) == 1
    assert "named no sweep" in capfd.readouterr().err


def test_it_starts_the_real_devteam_command() -> None:
    result = subprocess.run(  # noqa: S603 - our own code, not model-written code
        [*demo.DEVTEAM, "--version"], capture_output=True, text=True, check=True
    )

    assert result.stdout.startswith("devteam ")


def test_output_outside_the_code_page_of_windows_passes(run_demo, monkeypatch, capfd) -> None:
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")

    exit_code, _ = run_demo(eval={"prints": f"sweep {SWEEP}. Manifest: /дом/manifest.json"})

    assert exit_code == 0
    assert "/дом/manifest.json" in capfd.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no signal exit codes")
def test_a_step_that_is_killed_gives_the_exit_code_of_a_shell(run_demo) -> None:
    exit_code, calls = run_demo(score={"killed": True})

    assert exit_code == 128 + signal.SIGTERM
    assert [call[0] for call in calls] == ["eval", "score"]


def test_the_handler_of_ctrl_c_is_put_back(run_demo) -> None:
    before = signal.getsignal(signal.SIGINT)

    run_demo(eval={"prints": "", "exit": 1})

    assert signal.getsignal(signal.SIGINT) is before


@pytest.mark.skipif(sys.platform == "win32", reason="sends Ctrl-C to a POSIX process group")
@pytest.mark.parametrize("exit_of_eval", [130, 0, 1])
def test_ctrl_c_lets_the_running_step_finish_and_starts_no_other(
    tmp_path: Path, exit_of_eval: int
) -> None:
    # In a process group of its own, so that Ctrl-C reaches the command and its step together,
    # as in a terminal, and not this test process.
    script = tmp_path / "stand_in.py"
    script.write_text(STAND_IN, encoding="utf-8")
    plan = {"eval": {"prints": f"sweep {SWEEP}", "waits": True, "exit": exit_of_eval}}
    (tmp_path / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    code = (
        "import sys; from devteam.demo import demo_command; "
        f"sys.exit(demo_command({[sys.executable, str(script), str(tmp_path)]!r}))"
    )
    process = subprocess.Popen(  # noqa: S603 - our own code, not model-written code
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    guard = threading.Timer(15, process.kill)
    guard.start()
    try:
        while not (tmp_path / "waiting").exists() and process.poll() is None:
            time.sleep(0.02)
        os.killpg(process.pid, signal.SIGINT)
        out, err = process.communicate()
    finally:
        guard.cancel()

    assert process.returncode == 130
    assert "finished its runs" in out
    assert "Traceback" not in err
    assert ("eval --resume" in err) == (exit_of_eval != 0)
    assert len((tmp_path / "calls").read_text(encoding="utf-8").splitlines()) == 1
