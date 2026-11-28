"""Validated handoffs between roles, and the result types of an execution.

Planned types: TaskSpec, FunctionSignature, Plan (steps and acceptance criteria),
CodeRevision, TestSuite, TestResult, ExecutionReport, ChangeRequest, TestDispute and
AcceptanceDecision. Roles exchange these objects, never free text.

TaskSpec validates user input (empty or oversized specifications are rejected) for both
the dashboard and the CLI. A user's held-back acceptance checks are kept apart: the view
of a task that agents receive has no field for them.

A test ends as pass, fail, error, timeout or not run.

Requirements (docs/requirements.md): F1, F2, F7, F9.
"""
