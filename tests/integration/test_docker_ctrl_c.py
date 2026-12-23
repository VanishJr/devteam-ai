"""B-18: an execution that is going when Ctrl-C is pressed ends with its own result.

Marked `docker`: builds the sandbox image under a tag of its own and starts one real
container; skips itself when no Docker daemon is running. The sweep runner lets the runs
already going finish after Ctrl-C (`evaluation.runner`), so the signal must not reach the
code in the container: it would be stored as an error of the code.

The test presses Ctrl-C while the code runs, not while a `docker` command starts. On Linux a
new process belongs to the old session for less than a millisecond, and a signal in that
moment still ends it. The run is then voided as a Docker failure, which is safe.
"""

import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator

import pytest

from devteam.sandbox.docker_runner import DEFAULT_IMAGE, IMAGE_DIR

pytestmark = pytest.mark.docker

# The host process: it prints the name of its container, then notes Ctrl-C and goes on, as the
# runner does while it waits.
HOST = """
import signal, sys
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.docker_runner import DockerSandbox

class NamingSandbox(DockerSandbox):
    def _start(self, command):
        (name,) = [part for part in command if part.startswith("--name=")]
        print(name.removeprefix("--name="), flush=True)
        return super()._start(command)

signals = []
signal.signal(signal.SIGINT, lambda number, frame: signals.append(number))
code = "import time\\ntime.sleep(4)\\n"
report = NamingSandbox(image=sys.argv[1]).execute(code, [], SandboxLimits(timeout_s=20))
print(report.end_reason, report.load_error, len(signals) > 0, flush=True)
"""


def docker_is_running() -> bool:
    if shutil.which("docker") is None:
        return False
    info = subprocess.run(["docker", "info"], capture_output=True, check=False)  # noqa: S603, S607
    return info.returncode == 0


def container_is_running(name: str) -> bool:
    """Say whether the container with this name runs."""
    listing = subprocess.run(  # noqa: S603
        ["docker", "ps", "--quiet", "--filter", f"name=^{name}$"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return listing.stdout.strip() != ""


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
    removal = subprocess.run(  # noqa: S603
        ["docker", "image", "rm", own_tag],  # noqa: S607
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert removal.returncode == 0, removal.stderr


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="Windows has no process groups")
def test_ctrl_c_does_not_change_the_result_of_an_execution_that_is_going(image: str) -> None:
    host = subprocess.Popen(  # noqa: S603 - this Python, with the script above
        [sys.executable, "-c", HOST, image],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,  # a group of its own, so that the signal misses pytest
    )
    assert host.stdout is not None
    container = host.stdout.readline().strip()
    assert container
    give_up = time.monotonic() + 20
    while not container_is_running(container):
        assert host.poll() is None and time.monotonic() < give_up
        time.sleep(0.05)

    for _ in range(3):  # the code sleeps for 4 s, so it is still going
        if host.poll() is None:
            os.killpg(host.pid, signal.SIGINT)
        time.sleep(0.1)

    output, _ = host.communicate(timeout=30)
    assert output.split() == ["completed", "None", "True"]
