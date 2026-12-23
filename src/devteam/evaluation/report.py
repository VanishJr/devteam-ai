"""Generate the evaluation report, including every failure.

Applies the decision rule of docs/protocol.md, section 6, and lists every failed task by
cause. The report can be regenerated from the stored logs and scores.

What is here so far (B-18): `devteam report --sweep SWEEP_ID` prints pass rate, tokens and
USD per variant for a scored sweep (`evaluation.metrics`), its voided starts with their
causes and spend, and the model ids the provider returned. It warns about more than one
model and about a broken start rule. It needs a closed sweep and a complete scoring pass,
and uses the latest one, which must be about the sweep's files as they are now. It writes
nothing.

Requirements (docs/requirements.md): E6, R8.
"""

import sqlite3
import sys
from collections import Counter
from contextlib import closing

from devteam.config import Settings
from devteam.evaluation.manifest import (
    SweepFileError,
    load_interruptions,
    read_closure,
    read_manifest,
)
from devteam.evaluation.metrics import (
    MetricsError,
    VariantSummary,
    broken_start_rules,
    model_ids,
    summarize,
)
from devteam.llm.call_log import read_calls
from devteam.llm.pricing import UnknownModelError
from devteam.orchestrator.launch import database_path
from devteam.scoring.scores import (
    ScoresDatabaseError,
    finished_passes,
    open_scores,
    read_conditions,
    read_pass,
    scores_path,
)
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

COLUMNS = (
    "variant",
    "runs",
    "solved",
    "pass rate",
    "input tokens",
    "output tokens",
    "tokens/run",
    "USD",
)


class ReportRefusedError(Exception):
    """The sweep cannot be reported yet. The message says why."""


def report_command(*, sweep: str) -> int:
    """Run `devteam report` and return its exit code: 0, or 1 if the sweep cannot be reported."""
    try:
        settings = Settings()
    except (ValueError, OSError) as error:  # an invalid value, or a .env that cannot be read
        return _refuse(f"could not read the settings: {error}")
    try:
        manifest, manifest_hash = read_manifest(settings.state_dir, sweep)
        closed = read_closure(settings.state_dir, sweep)
        if closed is None:
            raise ReportRefusedError(f"sweep {sweep} is not closed, so it cannot be scored yet")
        closure, closure_hash = closed
        interruptions = load_interruptions(settings.state_dir, sweep)
        path = scores_path(settings)
        if not path.exists():
            raise ReportRefusedError(_not_scored(sweep))
        with closing(open_scores(path)) as scores:
            passes = finished_passes(scores, "sweep", sweep)
            if not passes:
                raise ReportRefusedError(_not_scored(sweep))
            rows = read_pass(scores, passes[-1])
            scored = read_conditions(scores, passes[-1])
        if (scored.manifest_sha256, scored.closure_sha256) != (manifest_hash, closure_hash):
            raise ReportRefusedError(
                f"the manifest or closing record of sweep {sweep} changed after scoring pass "
                f"{passes[-1]}"
            )
        database = database_path(settings)
        if not database.exists():  # connecting would make an empty one
            raise ReportRefusedError(f"there is no run-time database {database}")
        with closing(connect(database)) as conn:
            check, events = EventLog(conn).read_verified()
            calls = read_calls(conn, sweep)
        if not check.ok:
            raise ReportRefusedError(
                f"the event log fails its hash check at event {check.bad_seq}: {check.problem}"
            )
        summaries = summarize(manifest, closure, events, rows, calls)
    except (ReportRefusedError, SweepFileError, ScoresDatabaseError, MetricsError) as error:
        return _refuse(str(error))
    except UnknownModelError as error:
        return _refuse(str(error))
    except sqlite3.Error as error:
        return _refuse(f"a database cannot be read: {error}")
    print(
        f"sweep {sweep}: {len(manifest.task_ids)} tasks of {manifest.task_list}, "
        f"{manifest.repetitions} repetition(s), model {manifest.model}, scoring pass {passes[-1]}"
    )
    print(_table(summaries))
    causes = Counter((run.variant, run.cause) for run in interruptions if run.voided)
    for summary in summaries:
        if summary.voided:
            why = ", ".join(
                f"{cause} {count}"
                for (variant, cause), count in sorted(causes.items())
                if variant == summary.variant
            )
            print(
                f"voided and started again: {summary.variant} {summary.voided} ({why}), "
                f"USD {summary.voided_usd:.4f} on top"
            )
    for problem in broken_start_rules(manifest, events):
        print(f"warning: start rule broken (docs/protocol.md, section 10): {problem}")
    returned = model_ids(calls)
    print(f"model ids returned by the provider: {', '.join(returned) or 'none'}")
    if len(returned) > 1:
        print("warning: a sweep must use exactly one model (docs/protocol.md, section 4)")
    return 0


def _table(summaries: list[VariantSummary]) -> str:
    """Format one line per variant under a header, columns aligned."""
    rows = [COLUMNS] + [
        (
            summary.variant,
            str(summary.runs),
            str(summary.solved),
            f"{float(summary.pass_rate):.1%}",
            str(summary.input_tokens),
            str(summary.output_tokens),
            f"{float(summary.tokens_per_run):.0f}",
            f"{summary.usd:.4f}",
        )
        for summary in summaries
    ]
    widths = [max(len(row[column]) for row in rows) for column in range(len(COLUMNS))]
    lines = [
        "  ".join(
            cell.ljust(width) if column == 0 else cell.rjust(width)
            for column, (cell, width) in enumerate(zip(row, widths, strict=True))
        )
        for row in rows
    ]
    return "\n".join(lines)


def _not_scored(sweep: str) -> str:
    """Say that a sweep has no complete scoring pass, and how to make one."""
    return f"sweep {sweep} has no complete scoring pass: run `uv run devteam score --sweep {sweep}`"


def _refuse(message: str) -> int:
    """Print why the command stops, without a traceback, and return exit code 1."""
    print(f"devteam report: {message}", file=sys.stderr)
    return 1
