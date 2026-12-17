"""Reference check: run every pool task's reference solution against its hidden tests.

A task is eligible for the task lists only if its reference passes both suites in our own
sandbox in three of three runs, well within the scoring time limit. Runs before the lists
are frozen, so no task has to be excluded after results are known. Writes task IDs and
reason codes only.

`devteam preflight` calls `main`. For every task of the pool (the hidden records, plus the
tasks that the split excluded) it:

1. runs the reference solution through both hidden suites three times
   (`harness.run_suites`). Each suite of each run must pass and take at most one third of
   the scoring time limit (protocol, section 2);
2. checks the harness: a function with the task's name that returns `None` must fail each
   suite on its own. If it passes one, that suite tests nothing (for example, its tests
   sit under `if __name__ == "__main__":`) and the task is excluded.

`judge` turns the runs into one reason code, or none for an eligible task. A failure of
Docker or of the image is no result of a task: it stops the whole check
(`SandboxUnavailable`) and nothing is written.

The result goes to `<state dir>/preflight/` (by default `var/preflight/`, gitignored):
`result.json` with the pool size, the eligible IDs, the excluded IDs with reason codes,
the limits and the sandbox image, and `eligible.txt` with one eligible ID per line. Both
are written to a temporary file first and then renamed, so an interrupted check leaves
the previous result whole. `load_result` reads it back for the freeze (backlog B-09).

Requirements (docs/requirements.md): D1, E1.
"""

import keyword
import os
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from devteam.config import Settings
from devteam.sandbox.base import Sandbox, SandboxLimits
from devteam.sandbox.docker_runner import DockerSandbox, SandboxUnavailable
from devteam.scoring.harness import HiddenTestResult, run_suites, scoring_limits
from devteam.scoring.hidden_store import (
    HiddenDataError,
    hidden_task_ids,
    load_hidden_record,
    split_excluded_task_ids,
)

RUNS = 3  # reference runs per task (protocol, section 2)
TIME_SHARE = 3  # a suite may take at most 1/TIME_SHARE of the scoring time limit
FOLDER = "preflight"  # inside the state folder of the settings
RESULT_FILE = "result.json"
ELIGIBLE_FILE = "eligible.txt"
PROGRESS_EVERY = 10  # print a progress line after this many tasks

# Why a task is not eligible, most telling first; `judge` returns the first that applies,
# except that a suite stopped at the time limit makes the reference too slow before anything else.
Reason = Literal[
    "split_excluded",  # the split found no signature for it
    "record_invalid",  # its hidden record cannot be read or has no usable function name
    "reference_fails_asserts",  # the reference failed the original asserts in every run
    "reference_fails_plus",  # the reference failed the MBPP+ script in every run
    "reference_flaky",  # the reference passed some runs and failed others
    "reference_too_slow",  # a suite hit the scoring time limit or took more than a third of it
    "none_passes_asserts",  # a function that returns None passed the original asserts
    "none_passes_plus",  # a function that returns None passed the MBPP+ script
]


class PreflightError(Exception):
    """The check cannot run or its result cannot be read. The message holds no task content."""


class Exclusion(BaseModel):
    """A pool task that is not eligible, and the code of the reason."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: int = Field(ge=1)
    reason: Reason


class PreflightResult(BaseModel):
    """The outcome of the reference check: task IDs and reason codes, never task content."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pool_size: int = Field(ge=0)
    eligible: list[int]  # sorted
    excluded: list[Exclusion]  # sorted by task ID
    runs_per_task: int = Field(ge=1)
    scoring_timeout_s: float = Field(gt=0, allow_inf_nan=False)
    max_suite_s: float = Field(gt=0, allow_inf_nan=False)  # the time a suite may take
    image: str  # sandbox image tag and digest; empty if no task reached the sandbox
    finished_at: datetime

    @model_validator(mode="after")
    def each_task_once(self) -> Self:
        """Every pool task is either eligible or excluded, once."""
        excluded = [item.task_id for item in self.excluded]
        every = self.eligible + excluded
        if len(set(every)) != len(every) or len(every) != self.pool_size:
            raise ValueError("every pool task must be listed exactly once")
        if self.eligible != sorted(self.eligible) or excluded != sorted(excluded):
            raise ValueError("the task IDs must be sorted")
        return self

    def reasons(self) -> Counter[str]:
        """How many tasks were excluded for each reason."""
        return Counter(item.reason for item in self.excluded)


def none_function(entry_point: str) -> str:
    """Return the code of a function named `entry_point` that accepts anything and returns None.

    Raises ValueError if the name cannot be a function name, so that no text of a record
    can turn into code here.
    """
    if not entry_point.isidentifier() or keyword.iskeyword(entry_point):
        raise ValueError("the entry point is not a valid function name")
    return f"def {entry_point}(*args, **kwargs):\n    return None\n"


def judge(
    runs: Sequence[HiddenTestResult], none_result: HiddenTestResult, max_suite_s: float
) -> Reason | None:
    """Return why a task is not eligible, or None if it is.

    `runs` are the reference runs, `none_result` the run of the function that returns None.
    """
    suites = [suite for run in runs for suite in (run.asserts, run.plus)]
    # A suite stopped at the time limit did not pass, but not because the reference is wrong
    # or flaky: it is too slow. So this comes before the pass and fail checks.
    if any(suite.end_reason == "timeout" for suite in suites):
        return "reference_too_slow"
    asserts = [run.asserts.passed for run in runs]
    plus = [run.plus.passed for run in runs]
    if not any(asserts):
        return "reference_fails_asserts"
    if not any(plus):
        return "reference_fails_plus"
    if not (all(asserts) and all(plus)):
        return "reference_flaky"
    if max(suite.duration_s for suite in suites) > max_suite_s:
        return "reference_too_slow"
    if none_result.asserts.passed:
        return "none_passes_asserts"
    if none_result.plus.passed:
        return "none_passes_plus"
    return None


def check_task(task_id: int, sandbox: Sandbox, limits: SandboxLimits) -> tuple[Reason | None, str]:
    """Check one task. Returns its reason code (None if eligible) and the sandbox image.

    SandboxUnavailable is not caught: it is no result of the task.
    """
    try:
        record = load_hidden_record(task_id)
        none_code = none_function(record.entry_point)
    except (HiddenDataError, ValueError):
        return "record_invalid", ""
    runs = [run_suites(record.reference_solution, record, sandbox, limits) for _ in range(RUNS)]
    none_result = run_suites(none_code, record, sandbox, limits)
    return judge(runs, none_result, limits.timeout_s / TIME_SHARE), runs[0].image


def check_pool(
    task_ids: Sequence[int],
    split_excluded: Sequence[int],
    sandbox: Sandbox,
    limits: SandboxLimits,
    jobs: int,
    report: Callable[[str], None] | None = None,
) -> PreflightResult:
    """Check `task_ids` with `jobs` tasks at a time and combine everything into a result.

    Stops at the first error of any task, for example SandboxUnavailable, and raises it.
    Tasks not started yet are cancelled; those in progress finish first.
    """
    report = report or _print_now
    reasons: dict[int, Reason | None] = {}
    images: set[str] = set()
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        futures = {
            executor.submit(check_task, task_id, sandbox, limits): task_id for task_id in task_ids
        }
        try:
            pending = set(futures)
            while pending:
                done, pending = wait(pending, return_when=FIRST_EXCEPTION)
                for future in done:
                    reason, image = future.result()  # raises the task's error, if any
                    reasons[futures[future]] = reason
                    if image:
                        images.add(image)
                    if len(reasons) % PROGRESS_EVERY == 0 or len(reasons) == len(task_ids):
                        eligible = sum(1 for value in reasons.values() if value is None)
                        report(f"  checked {len(reasons)}/{len(task_ids)}, {eligible} eligible")
        except BaseException:
            executor.shutdown(wait=True, cancel_futures=True)
            raise
    if len(images) > 1:  # the image changed during the check: the runs do not compare
        raise PreflightError("the sandbox image changed during the check; run it again")

    for task_id in split_excluded:
        reasons.setdefault(task_id, "split_excluded")
    return PreflightResult(
        pool_size=len(reasons),
        eligible=sorted(task_id for task_id, reason in reasons.items() if reason is None),
        excluded=[
            Exclusion(task_id=task_id, reason=reason)
            for task_id, reason in sorted(reasons.items())
            if reason is not None
        ],
        runs_per_task=RUNS,
        scoring_timeout_s=limits.timeout_s,
        max_suite_s=limits.timeout_s / TIME_SHARE,
        image=images.pop() if images else "",
        finished_at=datetime.now(UTC),
    )


def result_folder(settings: Settings) -> Path:
    """The folder of the result: `preflight` in the state folder of the settings."""
    return settings.state_dir / FOLDER


def _write_atomically(path: Path, text: str) -> None:
    """Write `text` to a temporary file next to `path`, then rename it over `path`."""
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def write_result(result: PreflightResult, folder: Path) -> None:
    """Write `eligible.txt`, then `result.json`, each in one step.

    `result.json` is written last: it is the record that counts, and `load_result` reads
    only it.
    """
    folder.mkdir(parents=True, exist_ok=True)
    _write_atomically(
        folder / ELIGIBLE_FILE, "".join(f"{task_id}\n" for task_id in result.eligible)
    )
    _write_atomically(folder / RESULT_FILE, result.model_dump_json(indent=2) + "\n")


def load_result(settings: Settings | None = None) -> PreflightResult:
    """Read the result of the last complete reference check."""
    path = result_folder(settings or Settings()) / RESULT_FILE
    try:
        return PreflightResult.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise PreflightError(
            f"there is no reference check result in {path.parent}. Run "
            "`uv run devteam preflight` first."
        ) from None
    except (ValidationError, UnicodeDecodeError):
        raise PreflightError(f"{path} is not a valid reference check result") from None


def load_eligible_ids(settings: Settings | None = None) -> list[int]:
    """Return the eligible task IDs of the last complete reference check, sorted."""
    return load_result(settings).eligible


def _print_now(line: str) -> None:
    """Print a progress line at once, also when the output goes to a file or a pipe."""
    print(line, flush=True)


def _print_summary(result: PreflightResult) -> None:
    """Print the counts, and a warning for each kind of exclusion that needs a look."""
    print(f"Pool: {result.pool_size} tasks. Eligible: {len(result.eligible)}.")
    print(f"Excluded: {len(result.excluded)}.")
    reasons = result.reasons()
    for reason, count in sorted(reasons.items()):
        print(f"  {count:4d}  {reason}")
    hollow = reasons["none_passes_asserts"] + reasons["none_passes_plus"]
    if hollow:
        print(
            f"Warning: a function that returns None passed {hollow} task(s). Their tests check "
            "nothing, or the harness is wrong. Look into this before the freeze (B-09)."
        )
    if reasons["reference_too_slow"] or reasons["reference_flaky"]:
        print(
            "Note: slow or flaky references can come from a busy computer. Check those tasks "
            "again with `--jobs 1 --tasks ...` before the freeze."
        )


def main(
    jobs: int | None = None,
    task_ids: Sequence[int] | None = None,
    sandbox: Sandbox | None = None,
) -> int:
    """Run `devteam preflight` and return the exit code.

    With `task_ids` only those tasks are checked, the result is printed and nothing is
    written. `sandbox` exists for tests; the command uses Docker.
    """
    try:
        settings = Settings()
    except (ValueError, OSError) as error:  # an invalid value, or a .env that cannot be read
        print(f"devteam preflight: error: could not read the settings: {error}", file=sys.stderr)
        return 1
    jobs = settings.sweep_concurrency if jobs is None else jobs
    if jobs < 1:
        print("devteam preflight: error: --jobs must be 1 or more", file=sys.stderr)
        return 1
    limits = scoring_limits(settings)

    try:
        pool = hidden_task_ids()
        split_excluded = [task_id for task_id in split_excluded_task_ids() if task_id not in pool]
        if not pool and not split_excluded:
            raise PreflightError(
                "the hidden data folder holds no records. Run `uv run devteam data split` first."
            )
        if task_ids is not None:
            unknown = sorted(set(task_ids) - set(pool) - set(split_excluded))
            if unknown:
                raise PreflightError(f"these tasks are not in the pool: {unknown}")
            pool = sorted(set(task_ids) & set(pool))
            split_excluded = sorted(set(task_ids) & set(split_excluded))
        if sandbox is None:
            docker = DockerSandbox()
            docker.image_ref()  # a missing image or a stopped Docker fails here, not later
            sandbox = docker
        _print_now(
            f"Checking {len(pool)} reference solutions, {RUNS} runs each, {jobs} at a time; "
            f"a suite may take {limits.timeout_s / TIME_SHARE:g} s."
        )
        result = check_pool(pool, split_excluded, sandbox, limits, jobs)
    except (HiddenDataError, PreflightError, SandboxUnavailable) as error:
        print(f"devteam preflight: error: {error}", file=sys.stderr)
        print("Nothing was written.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("devteam preflight: stopped. Nothing was written.", file=sys.stderr)
        return 130

    _print_summary(result)
    if task_ids is not None:
        for item in result.excluded:
            print(f"  task {item.task_id}: {item.reason}")
        print("Only some tasks were checked, so nothing was written.")
        return 0
    folder = result_folder(settings)
    try:
        write_result(result, folder)
    except OSError as error:
        print(f"devteam preflight: error: could not write {folder}: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            "devteam preflight: stopped while writing. An earlier result, if any, is whole.",
            file=sys.stderr,
        )
        return 130
    print(f"Written to {folder}: {RESULT_FILE} and {ELIGIBLE_FILE}.")
    return 0
