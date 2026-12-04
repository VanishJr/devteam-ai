"""Read-only access to public task data and to the frozen ID lists in splits/.

The PublicTask type (in `devteam.domain.models`) has no test or solution fields by
construction. This is the only benchmark module that run-time code may import.

The two functions are signatures only for now, so that the engine can be written against
them. Their bodies arrive with backlog item B-05.

Requirements (docs/requirements.md): N4.
"""

from typing import Literal

from devteam.domain.models import PublicTask

SplitName = Literal["heldout_100", "dev", "extension"]


def load_public_task(task_id: int) -> PublicTask:
    """Return the public record of one benchmark task."""
    raise NotImplementedError("load_public_task arrives with backlog item B-05")


def load_task_ids(split: SplitName) -> list[int]:
    """Return the task IDs of one frozen list in splits/."""
    raise NotImplementedError("load_task_ids arrives with backlog item B-05")
