"""Reference check: run every pool task's reference solution against its hidden tests.

A task is eligible for the task lists only if its reference passes both suites in our own
sandbox in three of three runs, well within the scoring time limit. Runs before the lists
are frozen, so no task has to be excluded after results are known. Writes task IDs and
reason codes only.

Requirements (docs/requirements.md): D1, E1.
"""
