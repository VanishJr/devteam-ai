"""Docker implementation of the sandbox.

One disposable container per execution: no network, read-only root filesystem with a
small scratch area, memory limit with swap disabled, CPU and process limits, all
capabilities dropped, non-root user. Docker has no run-time limit of its own, so the host
stops the container at the wall-clock limit. The test that was running is recorded as a
timeout and later tests as not run.

How one execution works:

1. `docker run` starts a new container from the sandbox image (folder `image/`), by its
   image ID, with every limit as a flag, and the code and tests are sent to its runner on
   stdin.
2. The runner prints one JSON line per event: started, loaded, one result per finished
   test, done.
3. The host waits at most `timeout_s`, then kills the container. It also kills it when the
   event stream grows far beyond the output limit.
4. `docker inspect` tells whether it was stopped for memory (Docker's own mark, or a
   SIGKILL that step 3 did not send); then the container is removed, whatever happened,
   also after an error or Ctrl-C. If Docker cannot confirm the removal, the execution
   raises SandboxUnavailable instead of returning a report; after another error, that
   error is raised with a note that says so.
5. Without the event `started` the code never ran: Docker or the image failed, or the host
   was too slow. That is no result of the code, so it raises SandboxUnavailable too.
6. `build_report` turns the events and the way the execution ended into an
   ExecutionReport: one result per test, in order. Text from the container is made
   safe to save first.

The image is built with `build_command(DEFAULT_IMAGE)`. Its `--provenance=false` makes a
build from the cache give the same image ID again: by default BuildKit adds a record with
the build time, so every build gets a new ID.

Which image runs: at its first execution or `image_ref()` call, a sandbox asks Docker
which image its tag names (and again at each later call until Docker names an image ID),
and starts every container from that image ID. Each report names that image as tag and
ID, for example `devteam-sandbox:3@sha256:...`. A tag moved to another image later never
makes the sandbox run that image: it keeps its own image as long as Docker keeps it, and
once Docker has removed it, every execution raises SandboxUnavailable. With the
containerd image store, a new build of the tag removes the old image if no other tag
names it. The sandbox does not hold its image against that on purpose: it would need a
tag per image that nobody removes. A new sandbox reads the tag again.

Requirements (docs/requirements.md): N1, N2, E4.
"""

import json
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO

from devteam.domain.models import EndReason, ExecutionReport, TestCase, TestResult
from devteam.sandbox.base import SandboxLimits

IMAGE_DIR = Path(__file__).parent / "image"  # Dockerfile and runner.py
DEFAULT_IMAGE = "devteam-sandbox:3"  # raise the number when the image changes
CONTAINER_LABEL = "devteam.sandbox"  # every sandbox container carries it, for cleanup checks
SANDBOX_USER = "10001:10001"  # the non-root user created in the Dockerfile
DOCKER_CALL_TIMEOUT_S = 30  # for docker kill, inspect, rm, image inspect and image ls
IMAGE_ID_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")  # an ID as `docker image inspect` gives it
# The event stream escapes every non-ASCII character, so it can be several times longer
# than the output it carries. Far beyond this, the runner is not in control any more.
STREAM_FACTOR = 8
STREAM_EXTRA_BYTES = 1024 * 1024
STDERR_LIMIT_BYTES = 64 * 1024
KILLED_EXIT_CODE = 137  # 128 + 9: the process was ended by the signal SIGKILL


class SandboxUnavailable(RuntimeError):
    """Docker or the sandbox image cannot be used: a setup problem, not a result of the code."""


def build_command(tag: str) -> str:
    """Return the command that builds the sandbox image under `tag`, from the repository root."""
    return f"docker build --provenance=false --tag {tag} src/devteam/sandbox/image"


def docker_run_command(docker: str, name: str, image: str, limits: SandboxLimits) -> list[str]:
    """Return the `docker run` command line of one execution, with every limit as a flag.

    `DockerSandbox` passes an image ID as `image`, never a tag.
    """
    return [
        docker,
        "run",
        f"--name={name}",
        f"--label={CONTAINER_LABEL}=1",
        "--interactive",  # the code and tests arrive on stdin
        "--pull=never",  # a missing image is a setup error, not a slow download
        "--init",  # a tiny init process: every process ends when the runner ends
        "--network=none",
        "--read-only",
        f"--tmpfs=/scratch:rw,nosuid,nodev,noexec,size={limits.scratch_mb}m,mode=1777",
        "--ipc=none",  # no /dev/shm, so /scratch is the only writable place
        f"--memory={limits.memory_mb}m",
        f"--memory-swap={limits.memory_mb}m",  # equal to --memory: swap is disabled
        f"--cpus={limits.cpus}",
        f"--pids-limit={limits.pids}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--user={SANDBOX_USER}",
        image,
    ]


def parse_events(stream: bytes) -> list[dict]:
    """Read the runner's JSON lines. Stops at the first line that is not a JSON object."""
    events = []
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            break  # a cut-off last line, or the stream is no longer the runner's
        if not isinstance(event, dict):
            break
        events.append(event)
    return events


def _savable_text(value: object) -> object:
    """Replace lone surrogates in text from the container with '?'.

    JSON may carry a lone surrogate (for example from bytes decoded with
    `surrogateescape`), but no UTF-8 writer accepts one, so a report holding it could not
    be saved. Each one becomes '?', the character the runner counts it as against the
    output limit. Anything that is not a string is returned unchanged for the model to
    reject.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    return value


def _result_from_event(event: dict) -> TestResult | None:
    """Turn a runner result event into a TestResult, or None if it is malformed."""
    if event.get("outcome") not in ("pass", "fail", "error"):
        return None
    try:
        return TestResult(
            test_id=event["test_id"],
            outcome=event["outcome"],
            message=_savable_text(event["message"]),
            stdout=_savable_text(event["stdout"]),
            truncated=event["truncated"],
            duration_s=event["duration_s"],
        )
    except (KeyError, ValueError):
        return None


# Message for the test that was running when the execution was stopped from outside.
_STOPPED_DURING_TEST = {
    "timeout": "the time limit of {timeout_s:g} s was reached during this test",
    "out_of_memory": "the memory limit was reached during this test",
    "output_limit": "the output limit was passed during this test",
    "crashed": "the sandbox process ended during this test (exit code {exit_code})",
    "completed": "the runner reported no result for this test",
}
_STOPPED_DURING_LOAD = {
    "timeout": "the code did not finish loading within the time limit of {timeout_s:g} s",
    "out_of_memory": "the memory limit was reached while loading the code",
    "output_limit": "the output limit was passed while loading the code",
    "crashed": "the sandbox process ended while loading the code (exit code {exit_code})",
    "completed": "the runner did not report whether the code loaded",
}


def build_report(
    tests: Sequence[TestCase],
    events: Sequence[dict],
    end_reason: EndReason,
    *,
    exit_code: int | None,
    timeout_s: float,
    duration_s: float,
    image: str,
) -> ExecutionReport:
    """Combine the runner's events and the way the execution ended into a report.

    Every test gets exactly one result, in the order of `tests`. A test without a result
    event is the one that was running when the execution stopped, if the stop came from
    outside (time, memory, a crash); every later test is `not_run`.
    """
    details = {"timeout_s": timeout_s, "exit_code": exit_code}
    kinds = [event.get("event") for event in events]
    reported = {}
    for event in events:
        if event.get("event") == "result" and (result := _result_from_event(event)):
            reported.setdefault(result.test_id, result)

    if "load_error" in kinds:
        load_error = next(e for e in events if e.get("event") == "load_error").get("message")
        load_error = _savable_text(str(load_error or "the code did not load"))
    elif "loaded" not in kinds:
        load_error = _STOPPED_DURING_LOAD[end_reason].format(**details)
    else:
        load_error = None

    # The runner stops by itself after a test passes the output limit; that test has its
    # result already. Any other early end was imposed on the running test from outside.
    stopped_from_outside = "output_limit" not in kinds and "done" not in kinds
    results = []
    running_seen = False
    for test in tests:
        if load_error is None and test.test_id in reported:
            results.append(reported[test.test_id])
            continue
        if load_error is None and stopped_from_outside and not running_seen:
            running_seen = True
            outcome = "timeout" if end_reason == "timeout" else "error"
            message = _STOPPED_DURING_TEST[end_reason].format(**details)
            truncated = end_reason == "output_limit"
        else:
            outcome, message, truncated = "not_run", "", False
        results.append(
            TestResult(
                test_id=test.test_id,
                outcome=outcome,
                message=message,
                stdout="",
                truncated=truncated,
                duration_s=0,
            )
        )
    return ExecutionReport(
        load_error=load_error,
        results=results,
        end_reason=end_reason,
        duration_s=duration_s,
        image=image,
    )


class _StreamReader(threading.Thread):
    """Reads a pipe to its end in the background and keeps at most `limit` bytes.

    When more arrives, `on_overflow` is called once and the rest is read and dropped, so
    that the writer never blocks.
    """

    def __init__(
        self, pipe: IO[bytes], limit: int, on_overflow: Callable[[], None] | None = None
    ) -> None:
        super().__init__(daemon=True)
        self.pipe = pipe
        self.limit = limit
        self.on_overflow = on_overflow
        self.data = bytearray()
        self.overflowed = False

    def run(self) -> None:
        while chunk := self.pipe.read1(64 * 1024):
            if self.overflowed:
                continue
            room = self.limit - len(self.data)
            self.data += chunk[:room]
            if len(chunk) > room:
                self.overflowed = True
                if self.on_overflow is not None:
                    self.on_overflow()


def _check_unique_test_ids(tests: Sequence[TestCase]) -> None:
    """Raise ValueError if two tests share a test_id: their results could not be told apart."""
    seen = set()
    for test in tests:
        if test.test_id in seen:
            raise ValueError(f"the test_id {test.test_id!r} is used by more than one test")
        seen.add(test.test_id)


def _stop_client(process: subprocess.Popen[bytes]) -> None:
    """Kill the `docker run` client, so that it sends no further request to Docker.

    Used after an error, before the container is removed. Never raises an error of its own.
    """
    try:
        process.kill()
        process.wait(timeout=DOCKER_CALL_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        pass  # `docker rm --force` stops the container anyway


def _removal_unconfirmed(name: str, detail: str) -> str:
    """The message for a container that Docker did not confirm as removed."""
    return (
        f"the sandbox container {name} may not have been removed ({detail}). "
        f"Check with `docker ps --all` and remove it with `docker rm --force {name}`."
    )


def _feed(pipe: IO[bytes], payload: bytes) -> None:
    """Write the request to the container's stdin and close it."""
    try:
        pipe.write(payload)
        pipe.close()
    except OSError:
        pass  # the container ended before reading everything; the report says why


class DockerSandbox:
    """Implements the `Sandbox` protocol with one new Docker container per execution."""

    def __init__(self, image: str = DEFAULT_IMAGE, docker: str = "docker") -> None:
        """Use the image tag `image` and the Docker command line program `docker`.

        At the first execution or `image_ref()` call (and again at each later call until
        Docker names an image ID), Docker is asked which image the tag names; every
        container of this sandbox starts from that image ID.
        """
        self.image = image
        self.docker = docker
        self._image_id: str | None = None
        self._image_lock = threading.Lock()  # executions may run in parallel threads

    def execute(
        self, code: str, tests: Sequence[TestCase], limits: SandboxLimits
    ) -> ExecutionReport:
        """Load `code` in a new container, run `tests` in order and report each result.

        Raises ValueError when two tests share a test_id, and SandboxUnavailable when
        Docker or the image cannot be used, the runner did not start or the container may
        not have been removed.
        """
        tests = list(tests)
        _check_unique_test_ids(tests)
        image_id = self._pinned_image_id()  # the container starts from this ID, not the tag
        image_ref = self.image_ref()
        name = f"devteam-sandbox-{uuid.uuid4().hex[:12]}"
        payload = json.dumps(
            {
                "code": code,
                "tests": [test.model_dump() for test in tests],
                "output_limit_bytes": limits.output_mb * 1024 * 1024,
            }
        ).encode("utf-8")

        started = time.monotonic()
        process = self._start(docker_run_command(self.docker, name, image_id, limits))
        try:
            stream = _StreamReader(
                process.stdout,
                limit=STREAM_FACTOR * limits.output_mb * 1024 * 1024 + STREAM_EXTRA_BYTES,
                on_overflow=lambda: self._docker("kill", name),
            )
            errors = _StreamReader(process.stderr, limit=STDERR_LIMIT_BYTES)
            feeder = threading.Thread(target=_feed, args=(process.stdin, payload), daemon=True)
            for thread in (stream, errors, feeder):
                thread.start()

            timed_out = False
            try:
                process.wait(timeout=limits.timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                self._docker("kill", name)  # if this fails, `docker rm --force` stops it
                try:
                    process.wait(timeout=DOCKER_CALL_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    process.kill()  # the docker client itself hangs
                    process.wait()
            duration_s = time.monotonic() - started
            stream.join(DOCKER_CALL_TIMEOUT_S)
            errors.join(DOCKER_CALL_TIMEOUT_S)
            state = self._container_state(name)
            events = parse_events(bytes(stream.data))
            kinds = {event.get("event") for event in events}
        except BaseException as error:
            # Ctrl-C, a thread that cannot start, anything else: the container must not
            # outlive this call, and the error raised stays the original one.
            _stop_client(process)
            problem = self._remove(name)
            if problem is not None:
                error.add_note(problem)
            raise

        try:
            problem = self._remove(name)
        except BaseException as error:  # Ctrl-C while `docker rm` runs
            error.add_note(_removal_unconfirmed(name, "the removal was interrupted"))
            raise
        # No state: the container was never created, or Docker stopped answering.
        if state is None or "started" not in kinds:
            message = errors.data.decode("utf-8", "replace").strip()
            if not message and state is None:
                message = "docker did not report the state of the container"
            elif not message and timed_out:
                message = (
                    f"the time limit of {limits.timeout_s:g} s passed before the runner started"
                )
            elif not message:
                message = "the runner reported no start; if the image is old, build the image again"
            if state is None and self._image_is_gone(image_id):
                # Docker would only say "No such image: sha256:...", while the tag may exist.
                message = (
                    f"the sandbox image {image_ref} was removed from Docker after this sandbox "
                    f"began to use it, for example by a new build of the tag {self.image}. "
                    f"Start the command or the dashboard again, so that the tag is read "
                    f"again; if the tag is gone, build the image first: "
                    f"{build_command(self.image)}"
                )
            unavailable = SandboxUnavailable(f"docker could not start the sandbox: {message}")
            if problem is not None:
                unavailable.add_note(problem)
            raise unavailable
        if problem is not None:
            raise SandboxUnavailable(problem)

        end_reason: EndReason
        if stream.overflowed or "output_limit" in kinds:
            end_reason = "output_limit"
        elif timed_out:
            end_reason = "timeout"
        elif state.get("OOMKilled") or state.get("ExitCode") == KILLED_EXIT_CODE:
            # Docker marks the memory limit in an event of its own, which can come after the
            # exit or not at all. So a SIGKILL that this class did not send counts as the
            # memory limit too. Code that kills itself looks the same and gets the same reason.
            end_reason = "out_of_memory"
        elif "done" in kinds:
            end_reason = "completed"
        else:
            end_reason = "crashed"
        return build_report(
            tests,
            events,
            end_reason,
            exit_code=state.get("ExitCode"),
            timeout_s=limits.timeout_s,
            duration_s=duration_s,
            image=image_ref,
        )

    def image_ref(self) -> str:
        """Return the tag with the first image ID that Docker named for it.

        For example `devteam-sandbox:3@sha256:...`. Every container of this sandbox starts
        from that ID, so this is the image that ran, even if the tag has been moved since.
        Raises SandboxUnavailable while Docker names no image ID for the tag.
        """
        return f"{self.image}@{self._pinned_image_id()}"

    def _pinned_image_id(self) -> str:
        """Return the image ID that every container of this sandbox starts from.

        Each call asks Docker which image the tag names until Docker has named an image
        ID; later calls return that ID. The lock makes parallel first executions wait for
        one answer, so that they cannot start from two different images.
        """
        with self._image_lock:
            if self._image_id is None:
                result = self._docker("image", "inspect", "--format", "{{.Id}}", self.image)
                if result is None or result.returncode != 0:
                    raise SandboxUnavailable(
                        f"the sandbox image {self.image} was not found, or Docker is not "
                        f"running. Start Docker, then build the image: "
                        f"{build_command(self.image)}"
                    )
                image_id = result.stdout.strip()
                if IMAGE_ID_PATTERN.fullmatch(image_id) is None:
                    raise SandboxUnavailable(
                        f"Docker gave {image_id!r} as the ID of the sandbox image "
                        f"{self.image}, which is not an image ID (sha256: and 64 hex digits)"
                    )
                self._image_id = image_id
            return self._image_id

    def _image_is_gone(self, image_id: str) -> bool:
        """True only if Docker lists its images and `image_id` is not among them.

        When Docker does not answer, the image may still be there: False.
        """
        listing = self._docker("image", "ls", "--all", "--quiet", "--no-trunc")
        if listing is None or listing.returncode != 0:
            return False
        return image_id not in listing.stdout.split()

    def _start(self, command: list[str]) -> subprocess.Popen[bytes]:
        """Start the `docker run` client process with pipes for stdin, stdout and stderr.

        The client gets a session of its own. A terminal sends Ctrl-C to every process of the
        session's foreground group, and the client would pass it on to the code in the
        container: a run that should finish would get a wrong result. Windows has no
        sessions and ignores the option, so there Ctrl-C still reaches the client.

        For the same reason, closing the terminal ends this process but not the client. A
        container left that way is listed by `docker ps --filter label=devteam.sandbox`.
        """
        try:
            return subprocess.Popen(  # noqa: S603 - a fixed docker command, no shell
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except FileNotFoundError:
            raise SandboxUnavailable(
                f"the {self.docker!r} command was not found. Install and start Docker."
            ) from None

    def _remove(self, name: str) -> str | None:
        """Remove the container, running or not. Returns None once it is gone, else why not.

        When `docker rm --force` fails, the container list decides: a container that is
        gone already needs no removal. (Some Docker versions also fail `rm --force` for a
        container that was never created.)
        """
        removal = self._docker("rm", "--force", name)
        if removal is not None and removal.returncode == 0:
            return None
        listing = self._docker("ps", "--all", "--quiet", "--filter", f"name=^{name}$")
        if listing is not None and listing.returncode == 0 and not listing.stdout.strip():
            return None
        detail = removal.stderr.strip() if removal is not None else "docker did not answer"
        return _removal_unconfirmed(name, detail)

    def _container_state(self, name: str) -> dict | None:
        """Return Docker's state of the container (ExitCode, OOMKilled, ...), or None."""
        result = self._docker("inspect", "--format", "{{json .State}}", name)
        if result is None or result.returncode != 0:
            return None
        try:
            return json.loads(result.stdout)
        except ValueError:
            return None

    def _docker(self, *arguments: str) -> subprocess.CompletedProcess[str] | None:
        """Run a short docker command. Returns None if it could not run or hung."""
        try:
            return subprocess.run(  # noqa: S603 - a fixed docker command, no shell
                [self.docker, *arguments],
                capture_output=True,
                text=True,
                timeout=DOCKER_CALL_TIMEOUT_S,
                check=False,
                start_new_session=True,  # as in `_start`: Ctrl-C is for the host process only
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
