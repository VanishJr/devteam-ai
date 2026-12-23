"""B-17: `devteam score` gives the right results with real execution in the sandbox.

Marked `docker`: builds the sandbox image and starts real containers, and skips itself when
no Docker daemon is running; CI always has one. The sweep is made the way the sweep runner
of B-18 will make it: the engine runs every entry of a made-up manifest with a stand-in model
and a run-time sandbox that only "loads" code, and the closing record is written after the
last run. The scoring runs in Docker.
The hidden records and the code are made up: the real hidden data is not available in CI,
and assistants do not read it (AGENTS.md rule 1). Everything runs only inside the container.
"""

import hashlib
import math
import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path

import pytest

from devteam.config import Settings
from devteam.domain.models import (
    CodeRevision,
    ExecutionReport,
    FunctionSignature,
    PublicTask,
    TaskView,
)
from devteam.evaluation.manifest import (
    CLOSED_FILE,
    MANIFEST_FILE,
    CountedRun,
    ManifestEntry,
    SweepClosure,
    SweepManifest,
    sweep_folder,
)
from devteam.llm.client import LLMRequest, LLMResponse, RequestPart, TokenUsage
from devteam.orchestrator.engine import Engine
from devteam.orchestrator.launch import database_path
from devteam.orchestrator.roles import ModelCall
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.docker_runner import DEFAULT_IMAGE, IMAGE_DIR, DockerSandbox
from devteam.scoring import hidden_store, scorer
from devteam.scoring.hidden_store import HiddenRecord
from devteam.scoring.scores import finished_passes, open_scores, read_pass, scores_path
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

pytestmark = [pytest.mark.docker, pytest.mark.usefixtures("run_process")]

SWEEP_ID = "sweep-20261221T160000Z-0000000b"

PLUS = (
    "inputs = [[1], [10], [-7]]\n"
    "results = [2, 20, -14]\n"
    "for inp, exp in zip(inputs, results):\n"
    "    assert double(*inp) == exp\n"
)
# The code the stand-in model writes for each task.
CODE = {
    31: "def double(x):\n    return 2 * x\n",  # correct
    32: "def double(x):\n    return x + 2\n",  # wrong
    33: "import sys\n\ndef double(x):\n    sys.exit(0)\n",  # leaves early with exit code 0
}


def hidden_record(task_id: int) -> HiddenRecord:
    """A made-up record of a task that doubles a number."""
    marker = f"devteam-marker-{task_id:032x}"
    return HiddenRecord(
        task_id=task_id,
        entry_point="double",
        marker=marker,
        reference_solution=f"# {marker}\n{CODE[31]}",
        test_imports=[],
        asserts=["assert double(2) == 4", "assert double(-3) == -6", "assert double(0) == 0"],
        plus_test=f"# {marker}\n{PLUS}",
    )


class CodeLLM:
    """Answers each code call with the code of its task in `CODE`."""

    def count_input_tokens(self, request: LLMRequest) -> int:
        """Count one token per four characters of the prompt, rounded up."""
        return math.ceil(sum(len(part.text) for part in request.parts) / 4)

    def complete(self, request: LLMRequest, max_output_tokens: int) -> LLMResponse:
        """Return the code of the task named at the start of the prompt."""
        task_id = int(request.parts[0].text.split(":")[0].removeprefix("Task "))
        text = CodeRevision(code=CODE[task_id]).model_dump_json()
        usage = TokenUsage(input_tokens=300, output_tokens=100)
        return LLMResponse(text=text, usage=usage, model_id="scripted-llm", stop="end")


class LoadingSandbox:
    """The run-time sandbox of the sweep: says that every code loads, never runs it."""

    def execute(self, code: str, tests: Sequence, limits: SandboxLimits) -> ExecutionReport:
        """Return a report of a load with no test."""
        return ExecutionReport(
            load_error=None, results=[], end_reason="completed", duration_s=0.1, image="fake"
        )


class StubAuthor:
    """Stand-in for the single agent: the task text is the prompt, the answer is parsed."""

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Ask the model once and parse its answer."""
        request = LLMRequest(
            role="single",
            call_kind="code",
            prompt_version="test-stub",
            parts=[RequestPart(origin="task_field", text=task.text)],
            output_schema=CodeRevision.model_json_schema(),
        )
        return CodeRevision.model_validate_json(call_model(request).text)


def docker_is_running() -> bool:
    if shutil.which("docker") is None:
        return False
    info = subprocess.run(["docker", "info"], capture_output=True, check=False)  # noqa: S603, S607
    return info.returncode == 0


@pytest.fixture(scope="module")
def image() -> Iterator[str]:
    """Build the sandbox image from the Dockerfile (cached after the first build).

    It is built under a tag of its own, not DEFAULT_IMAGE: a test run then does not move the
    tag that a running sweep, preflight, scoring pass or dashboard reads, and a build of
    DEFAULT_IMAGE elsewhere cannot remove the image that this test runs.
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
    yield own_tag
    removal = subprocess.run(  # noqa: S603
        ["docker", "image", "rm", own_tag],  # noqa: S607
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert removal.returncode == 0, removal.stderr


@pytest.fixture
def sweep_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """A closed sweep over tasks 31 to 33, one variant, one repetition."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setitem(hidden_store.HiddenDataSettings.model_config, "env_file", None)
    for name in list(os.environ):
        if name.startswith("DEVTEAM_"):
            monkeypatch.delenv(name)
    folders = {name: tmp_path / name for name in ("state", "public", "hidden")}
    for folder in folders.values():
        folder.mkdir()
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(folders["state"]))
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(folders["public"]))
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(folders["hidden"]))
    monkeypatch.setenv("DEVTEAM_SCORING_TIMEOUT_S", "30")
    for task_id in CODE:
        task = PublicTask(
            task_id=task_id,
            text=f"Task {task_id}: double a number.",
            signature=FunctionSignature(name="double", parameters=["x"]),
        )
        (folders["public"] / f"{task_id}.json").write_text(task.model_dump_json(), "utf-8")
        (folders["hidden"] / f"{task_id}.json").write_text(
            hidden_record(task_id).model_dump_json(), "utf-8"
        )
    engine = Engine(
        database=database_path(Settings()),
        client=CodeLLM(),
        call_parameters={"provider": "scripted", "model": "scripted-llm", "effort": "medium"},
        token_cap=30_000,
        sandbox=LoadingSandbox(),
        sandbox_limits=SandboxLimits(timeout_s=5),
        code_author=StubAuthor(),
    )
    entries = [
        ManifestEntry(task_id=task_id, variant="single-oneshot", repetition=1) for task_id in CODE
    ]
    manifest = SweepManifest(
        sweep_id=SWEEP_ID,
        created_at="2026-12-21T16:00:00.000000+00:00",
        task_list="dev",
        task_ids=list(CODE),
        variants=["single-oneshot"],
        repetitions=1,
        seed=1,
        model="claude-haiku-5-5",
        effort="medium",
        token_cap=30_000,
        concurrency=1,
        max_sweep_usd="25",
        cost_bound_usd="0.045",
        entries=entries,
    )
    folder = sweep_folder(folders["state"], SWEEP_ID)
    folder.mkdir(parents=True)
    manifest_path = folder / MANIFEST_FILE
    manifest_path.write_text(manifest.model_dump_json(indent=2) + "\n", "utf-8", newline="\n")
    runs = []
    for entry in entries:
        task = PublicTask.model_validate_json(
            (folders["public"] / f"{entry.task_id}.json").read_text("utf-8")
        )
        run_id = engine.run_in_sweep(
            task, sweep_id=SWEEP_ID, variant=entry.variant, repetition=entry.repetition
        )
        runs.append(CountedRun(**entry.model_dump(), run_id=run_id))
    with closing(connect(database_path(Settings()))) as conn:
        head_seq, head_hash = EventLog(conn).head()
    closure = SweepClosure(
        sweep_id=SWEEP_ID,
        manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        head_seq=head_seq,
        head_hash=head_hash,
        closed_at="2026-12-21T16:05:00.000000+00:00",
        runs=runs,
    )
    (folder / CLOSED_FILE).write_text(
        closure.model_dump_json(indent=2) + "\n", "utf-8", newline="\n"
    )
    return SWEEP_ID


def score(sweep_id: str, image: str) -> int:
    """Run the command as it is, with a new Docker sandbox on the image of this test."""
    sandbox = DockerSandbox(image=image)
    return scorer.score_command(sweep=sweep_id, sandbox=sandbox, image_check=sandbox.image_ref)


def test_a_closed_sweep_is_scored_in_docker_the_same_way_twice(image: str, sweep_id: str) -> None:
    assert score(sweep_id, image) == 0
    assert score(sweep_id, image) == 0

    with closing(open_scores(scores_path(Settings()))) as conn:
        first, second = (
            read_pass(conn, number) for number in finished_passes(conn, "sweep", sweep_id)
        )
        recorded = conn.execute("SELECT image FROM passes WHERE pass_id = 1").fetchone()[0]
    by_task = {(row.revision.task_id, row.suite): row for row in first}
    assert first == second
    assert recorded.startswith(f"{image}@sha256:")
    assert by_task[(31, "asserts")].passed and by_task[(31, "plus")].passed
    assert by_task[(31, "plus")].final_line_seen is True
    assert by_task[(32, "asserts")].outcomes == ["pass", "fail", "fail"]
    assert not by_task[(32, "plus")].passed
    # Leaving early with exit code 0 passes nothing: the final line is never printed.
    assert not by_task[(33, "asserts")].passed
    assert by_task[(33, "plus")].final_line_seen is False
    assert not by_task[(33, "plus")].passed
