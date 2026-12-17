"""Access to the hidden data folder.

The only module that resolves the hidden folder at run time; the shared settings do not
contain it. It also defines the hidden record: the format that `devteam data split` writes
(backlog B-05) and the scorer reads (B-07). Nothing on the run-time side may know it
(implementation plan, section 4.3).

One file per task, `<task_id>.json`, plus `excluded.json` with the tasks that the split
left out and why. `hidden_data_dir` resolves the folder and `load_hidden_record` reads one
record; no other module resolves the folder (backlog B-07). `hidden_task_ids` and
`split_excluded_task_ids` list the pool for the reference check (backlog B-08).

Requirements (docs/requirements.md): N4.
"""

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from devteam.config import REPO_ROOT

EXCLUDED_FILE = "excluded.json"


class HiddenDataSettings(BaseSettings):
    """The hidden data folder, from `DEVTEAM_HIDDEN_DATA_DIR`; by default `data/hidden`.

    A relative path starts at the repository root.
    """

    model_config = SettingsConfigDict(
        env_prefix="DEVTEAM_",
        env_file=REPO_ROOT / ".env",
        env_ignore_empty=True,
        extra="ignore",
        frozen=True,
    )

    hidden_data_dir: Path = Path("data/hidden")

    @field_validator("hidden_data_dir")
    @classmethod
    def resolve_from_repo_root(cls, path: Path) -> Path:
        """Make a relative path absolute from the repository root, not the current folder."""
        return path if path.is_absolute() else REPO_ROOT / path


class HiddenRecord(BaseModel):
    """Everything about one task that agents must never see."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: StrictInt = Field(ge=1)
    entry_point: str = Field(min_length=1)  # the function that the hidden tests call
    # A unique random line for the leak audit. It is also the first line, as a comment, of
    # `reference_solution` and `plus_test`, so a copy of either text carries it along.
    marker: str = Field(min_length=1)
    reference_solution: str  # the MBPP+ reference solution
    test_imports: list[str]  # import lines that the original asserts need
    asserts: list[str]  # the original MBPP asserts, one test each
    plus_test: str  # the MBPP+ test script

    @field_validator("plus_test")
    @classmethod
    def holds_code(cls, script: str) -> str:
        """Refuse a script of blank lines and comments only: any code would pass it."""
        lines = [line.strip() for line in script.splitlines()]
        if all(not line or line.startswith("#") for line in lines):
            raise ValueError("the MBPP+ test script holds no code")
        return script


class HiddenDataError(Exception):
    """A hidden record is missing or invalid. The message never quotes the record."""


def hidden_data_dir() -> Path:
    """Return the hidden data folder. The only place in the code that resolves it."""
    return HiddenDataSettings().hidden_data_dir


def _field_name(location: tuple[int | str, ...]) -> str:
    """Name the place of a validation error, without any text from the file.

    An unknown key comes from the file, so its name is not repeated.
    """
    if not location:
        return "(whole record)"
    if location[0] not in HiddenRecord.model_fields:
        return "(unknown field)"
    return ".".join(map(str, location))


def load_hidden_record(task_id: int) -> HiddenRecord:
    """Return the hidden record of one task from the hidden data folder.

    Raises HiddenDataError if `task_id` is not a whole number from 1 up, or if the task has
    no record or its file is not a valid hidden record of that task.
    """
    # Checked before the path is built, as in `benchmark.public.load_public_task`: bool is a
    # subclass of int, and a string could leave the folder.
    if type(task_id) is not int or task_id < 1:
        raise HiddenDataError("a task ID must be a whole number from 1 up")
    path = hidden_data_dir() / f"{task_id}.json"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise HiddenDataError(
            f"no hidden record for task {task_id} in {path.parent}. Run "
            "`uv run devteam data fetch` and `uv run devteam data split` first."
        ) from None
    except UnicodeDecodeError:  # its repr holds the bytes of the file
        raise HiddenDataError(f"{path.name} in {path.parent} is not UTF-8 text") from None
    try:
        record = HiddenRecord.model_validate_json(text)
    except ValidationError as error:
        # pydantic's message quotes the input, which holds hidden tests. Name the fields only.
        fields = sorted({_field_name(item["loc"]) for item in error.errors()})
        raise HiddenDataError(
            f"{path.name} in {path.parent} is not a valid hidden record; check the fields {fields}"
        ) from None
    if record.task_id != task_id:
        raise HiddenDataError(f"{path.name} holds task {record.task_id}, not task {task_id}")
    return record


def hidden_task_ids() -> list[int]:
    """Return the IDs of the tasks that have a hidden record, sorted. Reads file names only.

    Only names that `devteam data split` writes count: `<task_id>.json` with a task ID from
    1 up in ASCII digits and no leading zero. `excluded.json` and any other file are not
    records.
    """
    folder = hidden_data_dir()
    if not folder.is_dir():
        raise HiddenDataError(
            f"there is no hidden data folder {folder}. Run `uv run devteam data fetch` and "
            "`uv run devteam data split` first."
        )
    task_ids = []
    for path in folder.iterdir():
        stem = path.stem
        if (
            path.suffix == ".json"
            and stem.isascii()
            and stem.isdigit()
            and not stem.startswith("0")
            and path.is_file()
        ):
            task_ids.append(int(stem))
    return sorted(task_ids)


def split_excluded_task_ids() -> list[int]:
    """Return the IDs of the pool tasks that the split left out (`excluded.json`), sorted.

    Their reasons are not returned: callers need the IDs only. No file means that the
    split excluded nothing. A file that is not a list of records with a whole-number
    `task_id` from 1 up raises HiddenDataError, without quoting the file.
    """
    path = hidden_data_dir() / EXCLUDED_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except UnicodeDecodeError:
        raise HiddenDataError(f"{path.name} in {path.parent} is not UTF-8 text") from None
    try:
        items = json.loads(text)
    except ValueError:
        raise HiddenDataError(f"{path.name} in {path.parent} is not valid JSON") from None
    task_ids = []
    for item in items if isinstance(items, list) else [None]:
        task_id = item.get("task_id") if isinstance(item, dict) else None
        if type(task_id) is not int or task_id < 1:
            raise HiddenDataError(
                f"{path.name} in {path.parent} must be a list of records, each with a "
                "task_id from 1 up"
            )
        task_ids.append(task_id)
    return sorted(set(task_ids))
