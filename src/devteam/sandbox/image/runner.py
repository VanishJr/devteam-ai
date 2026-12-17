"""Test runner inside the sandbox image. Runs only in the container, never on the host.

The host (`devteam.sandbox.docker_runner`) starts one container per execution and sends
one JSON object on stdin:

    {"code": "...", "tests": [{"test_id": "...", "source": "...",
     "expect_final_line": null}], "output_limit_bytes": 1048576}

The runner loads the code once, as the module `solution`, then runs each test in order in a
copy of that module: names that a test sets reach neither the code nor another test. It
writes one JSON line per event to its original stdout:

    {"event": "started"}                     before the code is loaded
    {"event": "loaded"}                      or {"event": "load_error", "message": "..."}
    {"event": "result", "test_id": "...", "outcome": "pass" | "fail" | "error",
     "message": "...", "stdout": "...", "truncated": false, "duration_s": 0.01}
    {"event": "output_limit"}                the output limit was passed; nothing runs after it
    {"event": "done"}                        after the last test

What the code prints is captured per test. All tests together may print at most
`output_limit_bytes`; the test that passes the limit is cut there, flagged and ends with an
error, and the execution stops. An exception message is cut to MAX_MESSAGE_CHARS
characters. The code cannot write to the event stream by accident: file descriptors 1 and 2
point to /dev/null while it runs.

Time, memory, processes, network and files are limited from outside by Docker and the
host. The runner only reports what finished. It guards against accidents, not against code
written on purpose to fake its own results.

Requirements (docs/requirements.md): F5, N1.
"""

import builtins
import io
import json
import os
import sys
import time
import traceback
import types

# The same value as MAX_MESSAGE_CHARS in devteam.domain.models, which this file cannot
# import: only runner.py is copied into the image. A unit test keeps the two equal.
MAX_MESSAGE_CHARS = 2000


class OutputLimitExceeded(BaseException):  # the name says what happened
    """Raised when the captured output passes the limit.

    A BaseException, so that an `except Exception` in the code under test does not catch it.
    """


class OutputBudget:
    """Bytes of output that all tests of one execution may still print."""

    def __init__(self, limit_bytes: int) -> None:
        self.limit_bytes = limit_bytes
        self.remaining = limit_bytes


class CapturedOutput(io.TextIOBase):
    """Stands in for sys.stdout during a test and keeps what is printed, up to the budget."""

    def __init__(self, budget: OutputBudget) -> None:
        self.budget = budget
        self.parts: list[str] = []
        self.truncated = False

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        data = text.encode("utf-8", "replace")
        if len(data) <= self.budget.remaining:
            self.parts.append(text)
            self.budget.remaining -= len(data)
            return len(text)
        kept = data[: self.budget.remaining].decode("utf-8", "ignore")
        self.parts.append(kept)
        self.budget.remaining = 0
        self.truncated = True
        raise OutputLimitExceeded(f"the output passed the limit of {self.budget.limit_bytes} bytes")

    def text(self) -> str:
        return "".join(self.parts)


class Discard(io.TextIOBase):
    """Stands in for sys.stderr: everything written to it is dropped."""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        return len(text)


def describe(error: BaseException, filename: str, source: str) -> str:
    """Exception type and text, plus the line of `source` where it was raised.

    Cut to MAX_MESSAGE_CHARS, as the report would cut it anyway: a huge exception text or
    source line must not fill the event stream and stop the whole execution.
    """
    message = "".join(traceback.format_exception_only(error)).strip()[:MAX_MESSAGE_CHARS]
    frames = traceback.extract_tb(error.__traceback__)
    lines = source.splitlines()
    for frame in reversed(frames):
        if frame.filename == filename and frame.lineno and frame.lineno <= len(lines):
            line = lines[frame.lineno - 1].strip()[:MAX_MESSAGE_CHARS]
            message = f"{message} (line {frame.lineno}: {line})"
            break
    return message[:MAX_MESSAGE_CHARS]


def ends_with_line(text: str, line: str) -> bool:
    """True if the last line of `text` is exactly `line`."""
    lines = text.rstrip("\n").split("\n")
    return lines[-1].rstrip("\r") == line


def run(request: dict, emit) -> None:
    """Load the code, run every test and report each event through `emit`."""
    emit({"event": "started"})  # without it, the host knows that the code never ran
    budget = OutputBudget(request["output_limit_bytes"])
    # A real module, registered as an import would do it: the standard library looks up the
    # module of a class by its name, for example for a dataclass with string annotations.
    module = types.ModuleType("solution")
    sys.modules["solution"] = module
    namespace = module.__dict__
    namespace["__builtins__"] = builtins

    sys.stdout = CapturedOutput(budget)  # what loading prints is counted, not reported
    try:
        code = compile(request["code"], "<solution>", "exec")
        exec(code, namespace)  # noqa: S102 - this file runs only inside the container
    except OutputLimitExceeded:
        emit({"event": "output_limit"})
        return
    except BaseException as error:  # every way the code can fail to load
        emit({"event": "load_error", "message": describe(error, "<solution>", request["code"])})
        emit({"event": "done"})
        return
    emit({"event": "loaded"})

    for test in request["tests"]:
        filename = f"<test {test['test_id']}>"
        output = CapturedOutput(budget)
        sys.stdout = output
        outcome, message, limit_passed = "pass", "", False
        # `import solution` in a test finds the copy too, not the code itself.
        test_module = types.ModuleType("solution")
        test_module.__dict__.update(namespace)
        sys.modules["solution"] = test_module
        started = time.perf_counter()
        try:
            exec(compile(test["source"], filename, "exec"), test_module.__dict__)  # noqa: S102
        except OutputLimitExceeded as error:
            outcome, message, limit_passed = "error", f"OutputLimitExceeded: {error}", True
        except AssertionError as error:
            outcome, message = "fail", describe(error, filename, test["source"])
        except BaseException as error:  # SystemExit and the like are errors too
            outcome, message = "error", describe(error, filename, test["source"])
        duration_s = time.perf_counter() - started
        sys.stdout = Discard()

        expected = test.get("expect_final_line")
        if (
            outcome == "pass"
            and expected is not None
            and not ends_with_line(output.text(), expected)
        ):
            outcome = "fail"
            message = f"the output does not end with the expected final line {expected!r}"

        emit(
            {
                "event": "result",
                "test_id": test["test_id"],
                "outcome": outcome,
                "message": message,
                "stdout": output.text(),
                "truncated": output.truncated,
                "duration_s": duration_s,
            }
        )
        if limit_passed:
            emit({"event": "output_limit"})
            return
    emit({"event": "done"})


def main() -> None:
    """Read the request, keep the event stream for the runner alone, run, and exit."""
    request = json.load(sys.stdin)
    sys.stdin = io.StringIO("")  # input() in the code under test gets EOFError

    # The event stream is a copy of the original stdout. Descriptors 1 and 2 then point to
    # /dev/null, so that the code under test cannot write into the stream by accident.
    events = os.fdopen(os.dup(1), "w", encoding="utf-8")
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    sys.stderr = Discard()

    def emit(event: dict) -> None:
        events.write(json.dumps(event, ensure_ascii=True) + "\n")
        events.flush()

    run(request, emit)
    # Skip atexit handlers and thread joins that the code under test may have registered.
    os._exit(0)


if __name__ == "__main__":
    main()
