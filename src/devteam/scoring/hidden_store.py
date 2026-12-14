"""Access to the hidden data folder.

The only module that resolves the hidden folder at run time; the shared settings do not
contain it. It also defines the hidden record: the format that `devteam data split` writes
(backlog B-05) and the scorer reads (B-07). Nothing on the run-time side may know it
(implementation plan, section 4.3).

One file per task, `<task_id>.json`, plus `excluded.json` with the tasks that the split
left out and why.

Requirements (docs/requirements.md): N4.
"""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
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
