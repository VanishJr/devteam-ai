"""Entry point of the engine: start a run.

The dashboard and the CLI start runs through `start_run` and never drive the state
machine themselves. The signature is fixed in docs/implementation-plan.md, section 4.5;
the body arrives with backlog items B-10 (engine) and B-16 (`single-oneshot`).

Requirements (docs/requirements.md): F12, F15.
"""

from devteam.domain.models import TaskSpec


def start_run(spec: TaskSpec, variant: str = "single-oneshot") -> str:
    """Start a run of `variant` on the task `spec` and return its run id."""
    raise NotImplementedError("start_run arrives with backlog items B-10 and B-16")
