"""B-18: Ctrl-C in the terminal reaches the host process, not the `docker` commands it started.

A terminal sends Ctrl-C to every process of its foreground group. The sweep runner lets the
runs already going finish, so their `docker` commands must not see it. No Docker here: a
stand-in program prints the session it runs in. The same with real containers is in
tests/integration/test_docker_ctrl_c.py.
"""

import os
import sys
from pathlib import Path

import pytest

from devteam.sandbox.docker_runner import DockerSandbox


@pytest.mark.skipif(not hasattr(os, "getsid"), reason="Windows has no sessions")
def test_docker_commands_run_in_a_session_of_their_own(tmp_path: Path) -> None:
    program = tmp_path / "docker"
    program.write_text(f"#!{sys.executable}\nimport os\nprint(os.getsid(0))\n", "utf-8")
    program.chmod(0o755)
    docker = DockerSandbox(docker=str(program))

    client = docker._start([str(program), "run"])
    run_session = int(client.communicate(timeout=20)[0])
    call_session = int(docker._docker("version").stdout)

    assert os.getsid(0) not in (run_session, call_session)
