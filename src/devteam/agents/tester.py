"""Tester role: write normal and adversarial tests and turn failures into change requests.

Tests are written from the task, the signature and the plan's acceptance criteria only,
never from the implementation, the coder's prompt or the plan's implementation steps.
After an execution the tester receives the execution report and writes the change
request. For a disputed test it derives the expected value again without any code.

Requirements (docs/requirements.md): F4, F6.
"""
