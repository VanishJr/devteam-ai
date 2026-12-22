"""B-08: the reference check gives the right verdicts with real execution in the sandbox.

Marked `docker`: builds the sandbox image and starts real containers, and skips itself when
no Docker daemon is running; CI always has one. The hidden records are made up, like the
code: the real hidden data is not available in CI, and assistants do not read it
(AGENTS.md rule 1). Everything runs only inside the container.
"""

import json
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from devteam.sandbox.docker_runner import DEFAULT_IMAGE, IMAGE_DIR, DockerSandbox
from devteam.scoring import preflight
from devteam.scoring.hidden_store import HiddenRecord

pytestmark = pytest.mark.docker


def make_record(task_id: int, reference: str, plus_test: str) -> HiddenRecord:
    marker = f"devteam-marker-{task_id:032x}"
    return HiddenRecord(
        task_id=task_id,
        entry_point="double",
        marker=marker,
        reference_solution=f"# {marker}\n{reference}",
        test_imports=[],
        asserts=["assert double(2) == 4", "assert double(-3) == -6", "assert double(0) == 0"],
        plus_test=f"# {marker}\n{plus_test}",
    )


GOOD = "def double(x):\n    return 2 * x\n"
PLUS = (
    "inputs = [[1], [10], [-7]]\n"
    "results = [2, 20, -14]\n"
    "for inp, exp in zip(inputs, results):\n"
    "    assert double(*inp) == exp\n"
)
RECORDS = [
    make_record(21, GOOD, PLUS),  # eligible
    make_record(22, "def double(x):\n    return x + 2\n", PLUS),  # the reference is wrong
    # The MBPP+ tests sit under a __main__ guard, so they never run: any code passes them.
    make_record(
        23,
        GOOD,
        "if __name__ == '__main__':\n" + "".join(f"    {line}\n" for line in PLUS.splitlines()),
    ),
]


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


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    for record in RECORDS:
        (hidden / f"{record.task_id}.json").write_text(record.model_dump_json(), "utf-8")
    (hidden / "excluded.json").write_text("[]", "utf-8")
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(hidden))
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DEVTEAM_SCORING_TIMEOUT_S", "30")
    return tmp_path


def test_the_reference_check_finds_good_wrong_and_hollow_tasks(sandbox, folders) -> None:
    assert preflight.main(jobs=2, sandbox=sandbox) == 0

    result = json.loads((folders / "state" / "preflight" / "result.json").read_text("utf-8"))
    assert result["pool_size"] == 3
    assert result["eligible"] == [21]
    assert result["excluded"] == [
        {"task_id": 22, "reason": "reference_fails_asserts"},
        {"task_id": 23, "reason": "none_passes_plus"},
    ]
    assert result["image"].startswith(f"{sandbox.image}@sha256:")
    assert (folders / "state" / "preflight" / "eligible.txt").read_text("utf-8") == "21\n"
