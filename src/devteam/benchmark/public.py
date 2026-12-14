"""Read-only access to public task data and to the frozen ID lists in splits/.

The PublicTask type (in `devteam.domain.models`) has no test or solution fields by
construction. This is the only benchmark module that run-time code may import.

`devteam data split` (backlog B-05) writes one public record per task, `<task_id>.json`,
into the public data folder of the settings. The ID lists in splits/ arrive with B-09:
one task ID per line.

Requirements (docs/requirements.md): N4.
"""

from typing import Literal

from devteam.config import REPO_ROOT, Settings
from devteam.domain.models import PublicTask

SplitName = Literal["heldout_100", "dev", "extension"]

SPLITS_DIR = REPO_ROOT / "splits"


def load_public_task(task_id: int) -> PublicTask:
    """Return the public record of one benchmark task."""
    # Checked before the path is built: a string like "../hidden/2" would leave the folder.
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id < 1:
        raise ValueError("a task ID must be a whole number from 1 up")
    path = Settings().public_data_dir / f"{task_id}.json"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise FileNotFoundError(
            f"no public record for task {task_id} in {path.parent}. Run `uv run devteam data "
            "fetch` and `uv run devteam data split` first."
        ) from None
    task = PublicTask.model_validate_json(text)
    if task.task_id != task_id:
        raise ValueError(f"{path.name} holds task {task.task_id}, not task {task_id}")
    return task


def load_task_ids(split: SplitName) -> list[int]:
    """Return the task IDs of one frozen list in splits/."""
    path = SPLITS_DIR / f"{split}.txt"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        raise FileNotFoundError(
            f"there is no list {path.name} in splits/ yet; the lists are frozen by B-09"
        ) from None
    return [int(line) for line in lines if line.strip()]
