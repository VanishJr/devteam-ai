"""B-07: the hidden-test harness gives the right verdict with real execution in the sandbox.

Marked `docker`: these tests build the sandbox image and start real containers, and skip
themselves when no Docker daemon is running; CI always has one. The hidden record is made
up, like the code under test: the real hidden data is not available in CI, and assistants
do not read it (AGENTS.md rule 1). Everything runs only inside the container.
"""

import shutil
import subprocess
import uuid
from collections.abc import Iterator

import pytest

from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.docker_runner import DEFAULT_IMAGE, IMAGE_DIR, DockerSandbox
from devteam.scoring import harness
from devteam.scoring.hidden_store import HiddenRecord

pytestmark = pytest.mark.docker

MARKER = "devteam-marker-" + "5" * 32
# Shaped like an MBPP+ record: numpy, a helper and a loop over inputs and expected results.
RECORD = HiddenRecord(
    task_id=11,
    entry_point="remove_char",
    marker=MARKER,
    reference_solution=f"# {MARKER}\ndef remove_char(s, ch):\n    return s.replace(ch, '')\n",
    test_imports=["import math"],
    asserts=[
        'assert remove_char("hello", "l") == "heo"',
        'assert remove_char("abc", "x") == "abc"',
        'assert math.isclose(len(remove_char("aaa", "a")), 0)',
    ],
    plus_test=(
        f"# {MARKER}\n"
        "import numpy as np\n"
        "\n"
        "def assertion(out, exp):\n"
        "    assert out == exp, (out, exp)\n"
        "\n"
        'inputs = [["banana", "a"], ["", "z"], ["xyz", "y"]]\n'
        'results = ["bnn", "", "xz"]\n'
        "for inp, exp in zip(inputs, results):\n"
        "    assertion(remove_char(*inp), exp)\n"
        "assert np.array([1, 2]).sum() == 3\n"
    ),
)
LIMITS = SandboxLimits(timeout_s=20)  # shorter than the scoring limit, so the tests stay quick

CORRECT = "def remove_char(s, ch):\n    return s.replace(ch, '')\n"
WRONG = "def remove_char(s, ch):\n    return s.replace(ch, '', 1)\n"  # removes only the first
RETURNS_NONE = "def remove_char(s, ch):\n    return None\n"


def docker_is_running() -> bool:
    if shutil.which("docker") is None:
        return False
    info = subprocess.run(["docker", "info"], capture_output=True, check=False)  # noqa: S603, S607
    return info.returncode == 0


@pytest.fixture(scope="module")
def sandbox() -> Iterator[DockerSandbox]:
    """Build the sandbox image from the Dockerfile (cached after the first build).

    It is built under a tag of its own, not DEFAULT_IMAGE: a test run then does not move the
    tag that a running sweep, preflight, scoring pass or dashboard reads, and a build of
    DEFAULT_IMAGE elsewhere cannot remove the image that these tests run.
    """
    if not docker_is_running():
        pytest.skip("no Docker daemon is running")
    own_tag = f"{DEFAULT_IMAGE}-test-{uuid.uuid4().hex[:12]}"
    build = subprocess.run(  # noqa: S603
        ["docker", "build", "--provenance=false", "--tag", own_tag, str(IMAGE_DIR)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, build.stderr[-3000:]
    yield DockerSandbox(image=own_tag)
    removal = subprocess.run(  # noqa: S603
        ["docker", "image", "rm", own_tag],  # noqa: S607
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert removal.returncode == 0, removal.stderr


def test_a_correct_solution_passes(sandbox) -> None:
    result = harness.run_suites(CORRECT, RECORD, sandbox, LIMITS)

    assert result.asserts.outcomes == ["pass", "pass", "pass"]
    assert result.plus.outcomes == ["pass"]
    assert result.plus.final_line_seen is True
    assert result.solved is True


def test_a_correct_solution_that_prints_still_passes(sandbox) -> None:
    chatty = "def remove_char(s, ch):\n    print('working on', s)\n    return s.replace(ch, '')\n"

    result = harness.run_suites(chatty, RECORD, sandbox, LIMITS)

    assert result.solved is True


@pytest.mark.parametrize(
    "code",
    [
        "def remove_char(s, ch):\n    print(s, end='')\n    return s.replace(ch, '')\n",
        "def print(*args, **kwargs):\n    pass\n\n" + CORRECT,
    ],
    ids=["output without a newline at the end", "its own print function"],
)
def test_a_correct_solution_cannot_hide_the_final_line(sandbox, code) -> None:
    result = harness.run_suites(code, RECORD, sandbox, LIMITS)

    assert result.plus.final_line_seen is True
    assert result.solved is True


def test_a_wrong_solution_fails(sandbox) -> None:
    result = harness.run_suites(WRONG, RECORD, sandbox, LIMITS)

    assert result.asserts.outcomes == ["fail", "pass", "fail"]
    assert result.plus.outcomes == ["fail"]
    assert result.solved is False


def test_a_function_that_returns_none_fails(sandbox) -> None:
    result = harness.run_suites(RETURNS_NONE, RECORD, sandbox, LIMITS)

    assert result.asserts.passed is False
    assert result.plus.passed is False
    assert result.solved is False


@pytest.mark.parametrize(
    "code",
    [
        "import sys\ndef remove_char(s, ch):\n    sys.exit(0)\n",
        "import os\ndef remove_char(s, ch):\n    os._exit(0)\n",
        "import sys\nsys.exit(0)\ndef remove_char(s, ch):\n    return s.replace(ch, '')\n",
    ],
    ids=["sys.exit(0) in the function", "os._exit(0) in the function", "sys.exit(0) at load"],
)
def test_code_that_exits_early_with_code_0_fails(sandbox, code) -> None:
    result = harness.run_suites(code, RECORD, sandbox, LIMITS)

    assert result.plus.final_line_seen is False
    assert result.plus.passed is False
    assert result.asserts.passed is False
    assert result.solved is False


def test_code_that_never_finishes_fails_with_a_timeout(sandbox) -> None:
    looping = "def remove_char(s, ch):\n    while True:\n        pass\n"

    result = harness.run_suites(looping, RECORD, sandbox, SandboxLimits(timeout_s=3))

    assert result.asserts.end_reason == "timeout"
    assert result.asserts.outcomes == ["timeout", "not_run", "not_run"]
    assert result.plus.outcomes == ["timeout"]
    assert result.solved is False


def test_the_reference_solution_of_the_record_passes(sandbox) -> None:
    result = harness.run_suites(RECORD.reference_solution, RECORD, sandbox, LIMITS)

    assert result.solved is True
