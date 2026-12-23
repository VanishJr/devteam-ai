"""B-18: an execution that is going when Ctrl-C is pressed ends with its own result.

Marked `docker`: builds the sandbox image under a tag of its own and starts one real
container; skips itself when no Docker daemon is running. The sweep runner lets the runs
already going finish after Ctrl-C (`evaluation.runner`), so the signal must not reach the
code in the container: it would be stored as an error of the code.
"""

import os
import shutil
import signal
import subprocess
import sys
import uuid
from collections.abc import Iterator

import pytest

from devteam.sandbox.docker_runner import DEFAULT_IMAGE, IMAGE_DIR

pytestmark = pytest.mark.docker

# The host process: it notes Ctrl-C and goes on, as the runner does while it waits.
HOST = """
import signal, sys
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.docker_runner import DockerSandbox

signals = []
signal.signal(signal.SIGINT, lambda number, frame: signals.append(number))
print("ready", flush=True)
code = "import time\\ntime.sleep(2)\\n"
report = DockerSandbox(image=sys.argv[1]).execute(code, [], SandboxLimits(timeout_s=20))
print(report.end_reason, report.load_error, len(signals) > 0, flush=True)
"""


def docker_is_running() -> bool:
    if shutil.which("docker") is None:
        return False
    info = subprocess.run(["docker", "info"], capture_output=True, check=False)  # noqa: S603, S607
    return info.returncode == 0


@pytest.fixture(scope="module")
def image() -> Iterator[str]:
    """Build the sandbox image under a tag of this module and remove the tag at the end."""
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
    yield own_tag
    subprocess.run(["docker", "image", "rm", own_tag], capture_output=True, check=True)  # noqa: S603, S607


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="Windows has no process groups")
def test_ctrl_c_does_not_change_the_result_of_an_execution_that_is_going(image: str) -> None:
    host = subprocess.Popen(  # noqa: S603 - this Python, with the script above
        [sys.executable, "-c", HOST, image],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,  # a group of its own, so that the signal misses pytest
    )
    assert host.stdout is not None
    assert host.stdout.readline() == "ready\n"

    # Every 0.2 s until it ends: while the container starts, runs the code and is removed.
    while host.poll() is None:
        os.killpg(host.pid, signal.SIGINT)
        try:
            host.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            continue

    assert host.stdout.read().split() == ["completed", "None", "True"]
