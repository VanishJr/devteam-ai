"""B-06: the Docker sandbox runs code in isolation and proves every limit.

Marked `docker`: these tests build the sandbox image once and start real containers. They
skip themselves when no Docker daemon is running; CI always has one (`ci.yml`). The code
they run is written here, not by a model, and it runs only inside the container.
"""

import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from typing import ClassVar

import pytest

from devteam.domain.models import MAX_MESSAGE_CHARS, ExecutionReport, TestCase
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.docker_runner import (
    DEFAULT_IMAGE,
    IMAGE_DIR,
    DockerSandbox,
    SandboxUnavailable,
    build_command,
)

pytestmark = pytest.mark.docker

FAST = SandboxLimits(timeout_s=5)  # shorter than the default, so the suite stays quick
ADD = "def add(a, b):\n    return a + b\n"


def docker_is_running() -> bool:
    if shutil.which("docker") is None:
        return False
    info = subprocess.run(["docker", "info"], capture_output=True, check=False)  # noqa: S603, S607
    return info.returncode == 0


class TrackedDockerSandbox(DockerSandbox):
    """A DockerSandbox that remembers the name of every container it starts.

    The leftover check looks only at these names. Another test run on the same Docker
    daemon then cannot make this one fail, nor this one the other.
    """

    started: ClassVar[list[str]] = []  # shared by every instance in this test run

    def _start(self, command: list[str]) -> subprocess.Popen[bytes]:
        names = [part.removeprefix("--name=") for part in command if part.startswith("--name=")]
        # Without a name the leftover check would silently check nothing.
        assert len(names) == 1, f"expected one --name=... in {command}"
        self.started.extend(names)
        return super()._start(command)


@pytest.fixture(scope="module")
def sandbox() -> Iterator[TrackedDockerSandbox]:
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
    yield TrackedDockerSandbox(image=own_tag)
    removal = subprocess.run(  # noqa: S603
        ["docker", "image", "rm", own_tag],  # noqa: S607
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert removal.returncode == 0, removal.stderr


def containers_left_by_this_run() -> set[str]:
    """Names of the containers started in this test run that `docker ps -a` still lists."""
    listing = subprocess.run(  # noqa: S603
        ["docker", "ps", "--all", "--format", "{{.Names}}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return set(listing.stdout.split()) & set(TrackedDockerSandbox.started)


@pytest.fixture(autouse=True)
def no_container_is_left() -> Iterator[None]:
    """Criterion: after each test, `docker ps -a` shows no container left from this run."""
    yield
    if TrackedDockerSandbox.started:
        assert containers_left_by_this_run() == set()


def case(test_id: str, source: str, expect_final_line: str | None = None) -> TestCase:
    return TestCase(test_id=test_id, source=source, expect_final_line=expect_final_line)


def outcomes(report) -> dict[str, str]:
    return {result.test_id: result.outcome for result in report.results}


# --- Criterion: a pinned image with a non-root user, Python 3.13 and a pinned numpy ---


def test_the_image_has_python_3_13_numpy_and_a_non_root_user(sandbox) -> None:
    source = (
        "import os, sys, numpy\n"
        "assert sys.version_info[:2] == (3, 13), sys.version\n"
        "assert numpy.__version__ == '2.5.5', numpy.__version__\n"
        "assert os.getuid() != 0 and os.getgid() != 0\n"
    )

    report = sandbox.execute("", [case("image", source)], FAST)

    assert outcomes(report) == {"image": "pass"}, report.results[0].message
    assert report.image.startswith(f"{sandbox.image}@sha256:")


# --- Criterion: one JSON line per finished test: pass, fail or error, with captured output ---


def test_each_test_ends_as_pass_fail_or_error_with_its_output(sandbox) -> None:
    tests = [
        case("pass", "print('hello')\nassert add(1, 2) == 3"),
        case("fail", "assert add(1, 2) == 4"),
        case("error", "add(1)"),
    ]

    report = sandbox.execute(ADD, tests, FAST)

    assert report.end_reason == "completed"
    assert report.load_error is None
    assert outcomes(report) == {"pass": "pass", "fail": "fail", "error": "error"}
    passed, failed, errored = report.results
    assert passed.stdout == "hello\n"
    assert failed.message.startswith("AssertionError")
    assert "assert add(1, 2) == 4" in failed.message
    assert errored.message.startswith("TypeError")


def test_code_that_does_not_load_is_reported_and_no_test_runs(sandbox) -> None:
    report = sandbox.execute("def add(a, b:\n", [case("t1", "pass"), case("t2", "pass")], FAST)

    assert report.load_error is not None and "SyntaxError" in report.load_error
    assert outcomes(report) == {"t1": "not_run", "t2": "not_run"}


@pytest.mark.parametrize(
    "code",
    [
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "@dataclass\n"
        "class Point:\n"
        "    x: int\n",
        "from dataclasses import dataclass\n"
        "@dataclass\n"
        "class Point:\n"
        "    x: int\n"
        "    next: 'Point | None' = None\n",
    ],
    ids=["future annotations", "quoted annotation"],
)
def test_code_with_a_dataclass_loads_as_it_does_in_a_module(sandbox, code) -> None:
    # dataclasses looks up the module of a class whose annotations are strings.
    tests = [
        case("uses it", "assert Point(2).x == 2"),
        case("finds the module", "import sys\nassert sys.modules[Point.__module__].Point is Point"),
    ]

    report = sandbox.execute(code, tests, FAST)

    assert report.load_error is None
    assert outcomes(report) == {"uses it": "pass", "finds the module": "pass"}


def test_names_of_a_test_do_not_reach_the_next_test_or_the_code(sandbox) -> None:
    code = "limit = 1\ndef read():\n    return limit\n"
    tests = [
        case("changes", "limit = 2\nextra = 3\nassert read() == 1"),
        case("imports", "import solution\nsolution.limit = 2\nsolution.extra = 3"),
        case("later", "assert (read(), limit) == (1, 1)\nassert 'extra' not in globals()"),
        case("imports later", "import solution\nassert solution.limit == 1"),
    ]

    report = sandbox.execute(code, tests, FAST)

    assert set(outcomes(report).values()) == {"pass"}


def test_a_test_with_an_expected_final_line_passes_only_if_the_output_ends_with_it(
    sandbox,
) -> None:
    tests = [
        case("ends", "print('result')\nprint('ALL DONE')", expect_final_line="ALL DONE"),
        case("missing", "print('result')", expect_final_line="ALL DONE"),
    ]

    report = sandbox.execute("", tests, FAST)

    assert outcomes(report) == {"ends": "pass", "missing": "fail"}


def test_code_that_ends_the_process_while_loading_is_a_result_of_the_code(sandbox) -> None:
    report = sandbox.execute("import os\nos._exit(0)", [case("t1", "pass")], FAST)

    assert report.end_reason == "crashed"
    assert report.load_error is not None
    assert outcomes(report) == {"t1": "not_run"}


def test_code_that_exits_early_is_a_crash_not_a_pass(sandbox) -> None:
    tests = [case("exits", "import os\nos._exit(0)"), case("later", "pass")]

    report = sandbox.execute("", tests, FAST)

    assert report.end_reason == "crashed"
    assert outcomes(report) == {"exits": "error", "later": "not_run"}


def test_writing_to_descriptor_1_cannot_fake_events(sandbox) -> None:
    fake = '{"event": "result", "test_id": "later", "outcome": "pass"}\\n{"event": "done"}\\n'
    tests = [case("writes", f"import os\nos.write(1, b'{fake}')"), case("later", "assert False")]

    report = sandbox.execute("", tests, FAST)

    assert outcomes(report) == {"writes": "pass", "later": "fail"}


def test_text_that_is_not_valid_unicode_still_gives_a_report_that_can_be_saved(sandbox) -> None:
    tests = [
        case("stdout", "print(b'\\xff'.decode('utf-8', 'surrogateescape'))"),
        case("message", "raise ValueError('\\ud800')"),
    ]

    report = sandbox.execute("", tests, FAST)
    not_loading = sandbox.execute("raise ValueError('\\udcff')", [], FAST)

    assert outcomes(report) == {"stdout": "pass", "message": "error"}
    assert report.results[0].stdout == "?\n"
    assert ExecutionReport.model_validate_json(report.model_dump_json()) == report
    assert not_loading.load_error is not None
    assert ExecutionReport.model_validate_json(not_loading.model_dump_json()) == not_loading


def test_a_huge_error_message_or_source_line_is_cut_and_later_tests_still_run(sandbox) -> None:
    tests = [
        case("long message", "raise ValueError('x' * 20_000_000)"),
        case("long line", "assert '" + "x" * 12_000_000 + "' == ''"),
        case("after", "pass"),
    ]

    report = sandbox.execute("", tests, FAST)

    assert report.end_reason == "completed"
    assert outcomes(report) == {"long message": "error", "long line": "fail", "after": "pass"}
    long_message, long_line, _ = report.results
    assert long_message.message.startswith("ValueError: xxx")
    assert long_line.message.startswith("AssertionError (line 1: assert 'xxx")
    assert len(long_message.message) == len(long_line.message) == MAX_MESSAGE_CHARS


# --- Criterion: new container per execution, with every isolation setting ---


def test_capabilities_are_dropped_and_new_privileges_are_blocked(sandbox) -> None:
    source = (
        "status = dict(line.split(':', 1) for line in open('/proc/self/status'))\n"
        "assert int(status['CapBnd'], 16) == 0, status['CapBnd']\n"
        "assert int(status['CapEff'], 16) == 0, status['CapEff']\n"
        "assert status['NoNewPrivs'].strip() == '1'\n"
    )

    report = sandbox.execute("", [case("caps", source)], FAST)

    assert outcomes(report) == {"caps": "pass"}, report.results[0].message


def test_each_execution_gets_a_new_container(sandbox) -> None:
    write = case("write", "open('/scratch/mark', 'w').write('x')")
    check = case("check", "import os\nassert not os.path.exists('/scratch/mark')")

    first = sandbox.execute("", [write], FAST)
    second = sandbox.execute("", [check], FAST)

    assert outcomes(first) == {"write": "pass"}
    assert outcomes(second) == {"check": "pass"}


# --- Criterion: the host stops the container at the wall-clock limit ---


def test_an_infinite_loop_times_out_within_the_limit_plus_2_seconds(sandbox) -> None:
    limits = SandboxLimits(timeout_s=3)
    tests = [case("before", "pass"), case("loop", "while True:\n    pass"), case("after", "pass")]

    started = time.monotonic()
    report = sandbox.execute("", tests, limits)
    elapsed = time.monotonic() - started

    assert elapsed < limits.timeout_s + 2
    assert report.end_reason == "timeout"
    assert outcomes(report) == {"before": "pass", "loop": "timeout", "after": "not_run"}


def test_code_that_never_finishes_loading_times_out(sandbox) -> None:
    report = sandbox.execute("while True:\n    pass\n", [case("t1", "pass")], SandboxLimits(3))

    assert report.end_reason == "timeout"
    assert report.load_error is not None and "time limit" in report.load_error
    assert outcomes(report) == {"t1": "not_run"}


# --- Criterion: allocating 1 GB ends the container with "out of memory" ---


def test_allocating_1_gb_ends_the_container_with_out_of_memory(sandbox) -> None:
    tests = [case("allocate", "data = b'x' * (1024 ** 3)"), case("after", "pass")]

    report = sandbox.execute("", tests, FAST)

    assert report.end_reason == "out_of_memory"
    assert outcomes(report) == {"allocate": "error", "after": "not_run"}
    # This test process on the host is still running, or this line would not run.


# --- Criterion: a network request from inside fails with a connection error ---


def test_a_network_request_fails_with_a_connection_error(sandbox) -> None:
    source = (
        "import socket\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 80), timeout=2)\n"
        "except OSError as error:\n"
        "    print(type(error).__name__)\n"
        "else:\n"
        "    raise AssertionError('the connection was opened')\n"
    )
    dns = "import socket\nsocket.getaddrinfo('example.com', 80)"

    report = sandbox.execute("", [case("connect", source), case("dns", dns)], FAST)

    assert outcomes(report) == {"connect": "pass", "dns": "error"}
    assert report.results[0].stdout.strip() in {"OSError", "TimeoutError", "ConnectionError"}
    assert "gaierror" in report.results[1].message


# --- Criterion: writing outside the scratch area fails, and so does more than 16 MB in it ---


@pytest.mark.parametrize("path", ["/tmp/x", "/etc/x", "/opt/devteam/x", "/dev/shm/x", "/x"])
def test_writing_outside_the_scratch_area_fails(sandbox, path) -> None:
    report = sandbox.execute("", [case("write", f"open({path!r}, 'w').write('x')")], FAST)

    result = report.results[0]
    assert result.outcome == "error"
    assert result.message.startswith(("OSError", "PermissionError", "FileNotFoundError"))


def test_the_scratch_area_takes_15_mb_but_not_17_mb(sandbox) -> None:
    fits = case("fits", "open('/scratch/f', 'wb').write(b'x' * (15 * 1024 * 1024))")
    too_big = case("too big", "open('/scratch/f', 'wb').write(b'x' * (17 * 1024 * 1024))")

    fitting = sandbox.execute("", [fits], FAST)
    overflowing = sandbox.execute("", [too_big], FAST)

    assert outcomes(fitting) == {"fits": "pass"}
    assert outcomes(overflowing) == {"too big": "error"}
    assert "No space left on device" in overflowing.results[0].message


# --- Criterion: 1,000 processes fail at the process limit and the execution ends in time ---


def test_starting_1000_processes_fails_at_the_limit_and_ends_in_time(sandbox) -> None:
    source = (
        "import os, time\n"
        "for _ in range(1000):\n"
        "    if os.fork() == 0:\n"
        "        time.sleep(60)\n"
        "        os._exit(0)\n"
    )
    tests = [case("fork", source), case("after", "pass")]

    started = time.monotonic()
    report = sandbox.execute("", tests, FAST)
    elapsed = time.monotonic() - started

    assert elapsed < FAST.timeout_s + 2
    assert report.end_reason == "completed"
    assert outcomes(report) == {"fork": "error", "after": "pass"}
    assert report.results[0].message.startswith("BlockingIOError")


# --- Criterion: output beyond 1 MB is cut and flagged ---


def test_output_beyond_1_mb_is_cut_and_flagged(sandbox) -> None:
    tests = [
        case("small", "print('a' * 1000)"),
        case("flood", "while True:\n    print('b' * 1000)"),
        case("after", "pass"),
    ]

    report = sandbox.execute("", tests, FAST)

    small, flood, after = report.results
    assert report.end_reason == "output_limit"
    assert (small.outcome, small.truncated) == ("pass", False)
    assert (flood.outcome, flood.truncated) == ("error", True)
    assert len(small.stdout) + len(flood.stdout) == 1024 * 1024
    assert after.outcome == "not_run"


# --- Building the image again from the same files keeps its image ID ---


def docker_cli(*arguments: str) -> None:
    result = subprocess.run(  # noqa: S603
        ["docker", *arguments],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-3000:]


def image_id(tag: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def remove_tag(tag: str) -> subprocess.CompletedProcess[str]:
    """Remove `tag`; an image that has no other tag is removed with it.

    Called in `finally`, so it raises nothing: an error there would hide the test's own. Each
    test checks the result itself: after its own assertions, or before the step that needs
    the image gone.
    """
    return subprocess.run(  # noqa: S603
        ["docker", "image", "rm", tag],  # noqa: S607
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )


def test_building_the_image_again_from_the_same_files_keeps_its_id(sandbox) -> None:
    # Otherwise every build of the tag would remove the image that a running sandbox uses
    # (containerd image store). The build command is the documented one, on a test-only tag.
    tag = f"devteam-sandbox:same-{uuid.uuid4().hex[:12]}"
    command = [*build_command(tag).split()[:-1], str(IMAGE_DIR)]
    try:
        docker_cli(*command[1:])
        first = image_id(tag)
        docker_cli(*command[1:])
        second = image_id(tag)
    finally:
        removal = remove_tag(tag)

    assert first == second == image_id(sandbox.image)
    assert removal.returncode == 0, removal.stderr


# --- Every container of one sandbox starts from the image that its report names ---


SHOW_MARK = [case("mark", "import os\nprint(os.environ.get('DEVTEAM_IMAGE_MARK'))")]


def build_marked_image(tmp_path, tag: str, mark: str) -> None:
    """Build the sandbox image plus `ENV DEVTEAM_IMAGE_MARK=<mark>` under `tag`.

    A new mark per test gives a new image ID, which no other test or run shares.
    """
    marked = tmp_path / "image"
    shutil.copytree(IMAGE_DIR, marked)
    with (marked / "Dockerfile").open("a") as dockerfile:
        dockerfile.write(f"\nENV DEVTEAM_IMAGE_MARK={mark}\n")
    docker_cli("build", "--provenance=false", "--tag", tag, str(marked))


def test_a_tag_moved_to_another_image_does_not_change_what_a_sandbox_runs(
    sandbox, tmp_path
) -> None:
    # This test's own tag: moving DEFAULT_IMAGE would disturb other tests and other runs.
    mark = uuid.uuid4().hex[:12]
    tag = f"devteam-sandbox:moved-{mark}"
    # The first image keeps the tag of the module's sandbox, so Docker keeps it after the
    # move. An image that Docker removes is the next test.
    docker_cli("tag", sandbox.image, tag)
    try:
        pinned = TrackedDockerSandbox(image=tag)
        before = pinned.execute("", SHOW_MARK, FAST)
        build_marked_image(tmp_path, tag, mark)  # the tag now names the marked image
        fresh = TrackedDockerSandbox(image=tag).execute("", SHOW_MARK, FAST)
        after = pinned.execute("", SHOW_MARK, FAST)
    finally:
        removal = remove_tag(tag)

    # A new sandbox reads the tag again and runs the marked image: the tag really moved.
    assert fresh.results[0].stdout.strip() == mark
    assert fresh.image != before.image
    # The first sandbox still runs the image it started with, and its report says so.
    assert before.results[0].stdout.strip() == after.results[0].stdout.strip() == "None"
    assert after.image == before.image
    assert removal.returncode == 0, removal.stderr


def test_an_image_removed_while_a_sandbox_uses_it_is_named_in_the_error(sandbox, tmp_path) -> None:
    mark = uuid.uuid4().hex[:12]
    tag = f"devteam-sandbox:removed-{mark}"
    build_marked_image(tmp_path, tag, mark)
    pinned = TrackedDockerSandbox(image=tag)
    try:
        first = pinned.execute("", SHOW_MARK, FAST)
    finally:
        removal = remove_tag(tag)  # its only tag: the image is removed too

    assert first.results[0].stdout.strip() == mark
    assert removal.returncode == 0, removal.stderr  # the rest of the test needs the image gone
    with pytest.raises(SandboxUnavailable, match="was removed from Docker") as raised:
        pinned.execute("", SHOW_MARK, FAST)
    assert first.image in str(raised.value)


# --- Setup problems are reported as such, not as results of the code ---


def test_a_missing_image_is_a_setup_error(sandbox) -> None:
    with pytest.raises(SandboxUnavailable, match="docker build"):
        TrackedDockerSandbox(image="devteam-sandbox:does-not-exist").execute("", [], FAST)


def test_a_container_that_cannot_start_is_a_setup_error(sandbox) -> None:
    class MissingProgram(TrackedDockerSandbox):
        """Asks for a program that the image does not have, so the runner never starts."""

        def _start(self, command: list[str]) -> subprocess.Popen[bytes]:
            return super()._start([*command[:-1], "--entrypoint=/missing", command[-1]])

    with pytest.raises(SandboxUnavailable, match="could not start the sandbox.*/missing"):
        MissingProgram(image=sandbox.image).execute(
            ADD, [case("t1", "assert add(1, 2) == 3")], FAST
        )
