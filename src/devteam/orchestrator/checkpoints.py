"""Resume, replay and retry.

- Find interrupted runs at startup: runs whose event log has no final event.
- Resume a run from its last completed event without repeating a paid call.
- Replay a stored execution: run the saved code and tests in the sandbox again.
- Retry: start a new attempt, linked to the original, from a checkpoint (after the plan
  or after the tests).

Requirements (docs/requirements.md): F13, F15.
"""
