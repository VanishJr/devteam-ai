"""Metrics and paired statistics.

Reads the scores database (read-only) and the event log. Pass rate, pass rate at equal
spend, valid-code rate, regression rate, iterations, cost, collaborative overhead,
execution cost and agent-test quality, with paired bootstrap intervals over tasks. Only
runs listed in the sweep manifest count. Definitions are in docs/protocol.md, sections 6
to 8.

What is here so far (B-18): pass rate, tokens and USD per variant of a scored sweep.

- The official runs are those of the closing record: one per entry of the manifest.
- The final revision of a run is the one its final event names: the revision of
  `run_ready_for_review`, the last complete revision of `run_budget_exhausted`, or for
  `run_failed` the last revision saved. A run without one is not solved.
- A run is solved if its final revision passed both hidden suites in the scoring pass.
- Pass rate: the mean over tasks of the mean of "solved" over the repetitions of a task
  (protocol, section 6). Repetitions are averaged first, never pooled.
- Tokens and USD are summed over the call log of the start that counts, not over its runs: a
  run continued after an interruption reuses the logged answers of the earlier one, so a sum
  over runs would count those calls twice (`storage.queries`). Every billed attempt counts,
  a failed one too if the provider reported its tokens. USD uses the price of the manifest's
  model (`llm.pricing`).
- A voided start (protocol, section 10) is no official run. Voided starts are counted per
  variant, and their tokens are kept apart from the spend of the official runs.
- `broken_start_rules` lists what the start rules of the protocol forbid and no code
  refuses: a new start after a final event of the entry, and a start number above 2.

Requirements (docs/requirements.md): E1, N7.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from devteam.domain.events import (
    RevisionCreated,
    RunBudgetExhausted,
    RunFailed,
    RunReadyForReview,
    TaskSubmitted,
    read_event,
)
from devteam.evaluation.manifest import SweepClosure, SweepManifest, entry_key
from devteam.llm.call_log import LoggedCall
from devteam.llm.pricing import cost_usd
from devteam.scoring.scores import SuiteScore
from devteam.storage.event_log import Event

FINAL_EVENTS = {event.event_type for event in (RunReadyForReview, RunBudgetExhausted, RunFailed)}


class MetricsError(ValueError):
    """The stored data does not fit together, for example a revision without a score."""


@dataclass(frozen=True)
class VariantSummary:
    """Pass rate, tokens and USD of one variant over the official runs of a sweep."""

    variant: str
    runs: int
    solved: int
    pass_rate: Fraction  # mean over tasks of the mean over repetitions
    input_tokens: int
    output_tokens: int
    usd: Decimal
    voided: int  # entries whose first start was voided
    voided_usd: Decimal  # spent by those starts, on top of `usd`

    @property
    def tokens_per_run(self) -> Fraction:
        """Input plus output tokens per official run."""
        return Fraction(self.input_tokens + self.output_tokens, self.runs)


def final_revision(events: Sequence[Event]) -> int | None:
    """Return the final revision of a finished run from its events, or None if it has none."""
    saved = [read_event(event) for event in events if event.event_type == "revision_created"]
    end = read_event(events[-1])
    if isinstance(end, RunReadyForReview):
        return end.revision
    if isinstance(end, RunBudgetExhausted):
        return end.final_revision
    if isinstance(end, RunFailed):
        numbers = [event.revision for event in saved if isinstance(event, RevisionCreated)]
        return numbers[-1] if numbers else None
    raise MetricsError(f"run {events[-1].run_id} has not finished: it ends with {end.event_type}")


def summarize(
    manifest: SweepManifest,
    closure: SweepClosure,
    events: Sequence[Event],
    scores: Sequence[SuiteScore],
    calls: Sequence[LoggedCall],
) -> list[VariantSummary]:
    """Return the summary of every variant of the manifest, in its order."""
    by_run: dict[str, list[Event]] = defaultdict(list)
    for event in events:
        if event.run_id is not None:
            by_run[event.run_id].append(event)
    passed = {
        (score.revision.run_id, score.revision.revision, score.suite): score.passed
        for score in scores
    }

    solved_by_task: dict[tuple[str, int], list[bool]] = defaultdict(list)
    for run in closure.runs:
        revision = final_revision(by_run[run.run_id])
        solved = False
        if revision is not None:
            try:
                solved = (
                    passed[(run.run_id, revision, "asserts")]
                    and passed[(run.run_id, revision, "plus")]
                )
            except KeyError:
                raise MetricsError(
                    f"revision {revision} of run {run.run_id} has no score in this pass"
                ) from None
        solved_by_task[(run.variant, run.task_id)].append(solved)

    counted_start = {
        entry_key(run): _submitted(by_run[run.run_id]).start or 1 for run in closure.runs
    }
    tokens: dict[tuple[str, bool], list[int]] = defaultdict(lambda: [0, 0])
    for call in calls:
        highest = counted_start.get((int(call.run.task_id), call.run.variant, call.run.repetition))
        if call.usage is not None and highest is not None:
            spent = tokens[(call.run.variant, (call.run.start or 1) < highest)]
            spent[0] += call.usage.input_tokens
            spent[1] += call.usage.output_tokens

    summaries = []
    for variant in manifest.variants:
        per_task = [
            Fraction(
                sum(solved_by_task[(variant, task_id)]), len(solved_by_task[(variant, task_id)])
            )
            for task_id in manifest.task_ids
        ]
        input_tokens, output_tokens = tokens[(variant, False)]
        summaries.append(
            VariantSummary(
                variant=variant,
                runs=sum(len(solved_by_task[(variant, task_id)]) for task_id in manifest.task_ids),
                solved=sum(
                    sum(solved_by_task[(variant, task_id)]) for task_id in manifest.task_ids
                ),
                pass_rate=sum(per_task, Fraction(0)) / len(per_task),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                usd=cost_usd(manifest.model, input_tokens, output_tokens),
                voided=sum(key[1] == variant and start > 1 for key, start in counted_start.items()),
                voided_usd=cost_usd(manifest.model, *tokens[(variant, True)]),
            )
        )
    return summaries


def _submitted(events: Sequence[Event]) -> TaskSubmitted:
    """Return the first event of a run."""
    first = read_event(events[0]) if events else None
    if not isinstance(first, TaskSubmitted):
        raise MetricsError("a counted run does not start with task_submitted")
    return first


def broken_start_rules(manifest: SweepManifest, events: Sequence[Event]) -> list[str]:
    """List the runs of the sweep that break a start rule of the protocol, section 10."""
    entries = {entry_key(entry) for entry in manifest.entries}
    runs: dict[str, tuple[tuple[int, str, int], int]] = {}
    finished: dict[tuple[int, str, int], int] = {}  # the highest start with a final event
    broken = []
    for event in events:
        if event.event_type == TaskSubmitted.event_type:
            run = read_event(event)
            if not isinstance(run, TaskSubmitted) or run.sweep_id != manifest.sweep_id:
                continue
            key = (int(run.ids.task_id), run.variant, run.repetition or 1)
            if key not in entries:
                continue
            start = run.start or 1
            runs[run.ids.run_id] = (key, start)
            where = f"task {key[0]}, {key[1]}, repetition {key[2]}: start {start}"
            if start > 2:
                broken.append(f"{where} is above 2")
            if start > finished.get(key, start):
                broken.append(f"{where} came after start {finished[key]} had a final event")
        elif event.run_id in runs and event.event_type in FINAL_EVENTS:
            key, start = runs[event.run_id]
            finished[key] = max(start, finished.get(key, start))
    return broken


def model_ids(calls: Sequence[LoggedCall]) -> list[str]:
    """Return the model ids the provider returned in a sweep, sorted. A sweep must have one."""
    return sorted({call.response.model_id for call in calls if call.response is not None})
