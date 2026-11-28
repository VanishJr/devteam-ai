"""Event types written to the append-only log.

One event per step of a run: task submitted, plan created, revision created, tests
created, execution finished, change requested, test disputed, test changed, run ready for
review, run failed, run budget-exhausted, changes requested by human, run approved, run
exported, run resumed, attempt started from a checkpoint.

Every event carries the IDs of its project, task, attempt, parent attempt and run. The
current state of a run is always derived by replaying its events. There is no
"interrupted" event: a killed process cannot write one. An interrupted run is a run whose
log has no final event.

Requirements (docs/requirements.md): F9, F13, N3.
"""
