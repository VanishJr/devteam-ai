"""The files of a sweep: its manifest, its interrupted runs and its closing record.

A sweep runs every chosen variant on every task of a frozen list, or on the first tasks of
the dev list (`--limit`), a number of times (repetitions). `task_ids` of the manifest holds
the tasks it runs. Its files live in `<state folder>/sweeps/<sweep id>/`:

- `manifest.json`, written before the first model call. It lists the official runs, one
  entry per task, variant and repetition, in the order they start, and everything that
  fixes them: model, effort, token cap, seed, concurrency, USD cap and cost bound. Only
  these runs count (docs/protocol.md, section 10).
- `interrupted.json`, the runs that stopped without a final event, each with its cause. The
  event log shows that a run stopped, but not why; the runner needs the cause to tell a
  voided run from one that is continued (protocol, section 10).
- `closed.json`, written once when every entry has a run that counts (protocol, section 10).
  It records the SHA-256 of the manifest file, the head of the event log (`EventLog.head`)
  and the run that counts for each entry. Only a closed sweep can be scored (protocol,
  section 9).

The sweep runner (`devteam eval`, B-18) writes these files through this module; the scorer
(B-17) and the report read them. Each file is written whole or not at all: a temporary
file, then a rename. The manifest and the closing record are never replaced. The files use
`\\n` line ends on every OS, so the SHA-256 of a file is the same everywhere. A damaged
file, or one that cannot be read, is refused without quoting it, unknown keys included.

This is run-time code: it reads no score and no hidden data, and both sides may import it.

Requirements (docs/requirements.md): E1, E2, N5.
"""

import hashlib
import os
import random
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import Field, StrictInt, StrictStr, ValidationError, model_validator

from devteam.benchmark.public import SplitName
from devteam.domain.events import VariantName
from devteam.domain.models import FrozenModel

SWEEPS_FOLDER = "sweeps"
MANIFEST_FILE = "manifest.json"
INTERRUPTED_FILE = "interrupted.json"
CLOSED_FILE = "closed.json"
# A sweep id is also a folder name and the project of its runs, so it has a fixed shape:
# "sweep-", the UTC time it was made, and eight random hex digits.
SWEEP_ID_PATTERN = r"^sweep-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$"

TaskId = Annotated[StrictInt, Field(ge=1)]
Count = Annotated[StrictInt, Field(ge=1)]
Sha256 = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
SweepId = Annotated[StrictStr, Field(pattern=SWEEP_ID_PATTERN)]


class SweepFileError(ValueError):
    """A manifest or closing record is missing, damaged or does not fit its sweep."""


class ManifestEntry(FrozenModel):
    """One official run: a task, a variant and a repetition."""

    task_id: TaskId
    variant: VariantName
    repetition: Count


# (task id, variant, repetition): the key of an entry, and of a run of a sweep.
EntryKey = tuple[int, str, int]


def entry_key(entry: "ManifestEntry | CountedRun") -> EntryKey:
    """Return the key of an entry, or of the entry a counted run is for."""
    return (entry.task_id, entry.variant, entry.repetition)


class SweepManifest(FrozenModel):
    """The official runs of a sweep and what fixes them. Written before the first call."""

    sweep_id: SweepId
    created_at: StrictStr  # UTC, ISO 8601
    task_list: SplitName
    task_ids: list[TaskId] = Field(min_length=1)
    variants: list[VariantName] = Field(min_length=1)
    repetitions: Count
    seed: Annotated[StrictInt, Field(ge=0)]
    model: StrictStr = Field(min_length=1)
    effort: StrictStr = Field(min_length=1)
    token_cap: Count
    concurrency: Count
    max_sweep_usd: StrictStr  # the USD cap of the settings, as decimal text
    cost_bound_usd: StrictStr  # runs x token cap x output price, as decimal text
    entries: list[ManifestEntry]

    @model_validator(mode="after")
    def entries_are_the_runs(self) -> Self:
        """Require unique tasks and variants, and every run once, group by group.

        The groups are the tasks of each repetition, in order; within a group the variants
        may come in any order. How the seed orders them is the runner's business: the order
        depends on Python's random module, and a manifest must stay readable after an update.
        """
        if len(set(self.task_ids)) != len(self.task_ids):
            raise ValueError("a task appears twice in task_ids")
        if len(set(self.variants)) != len(self.variants):
            raise ValueError("a variant appears twice in variants")
        groups = [
            (repetition, task_id)
            for repetition in range(1, self.repetitions + 1)
            for task_id in self.task_ids
        ]
        size = len(self.variants)
        found = [self.entries[index : index + size] for index in range(0, len(self.entries), size)]
        if len(found) != len(groups) or any(
            sorted(entry_key(entry) for entry in group)
            != sorted((task_id, variant, repetition) for variant in self.variants)
            for group, (repetition, task_id) in zip(found, groups, strict=False)
        ):
            raise ValueError("the entries are not every run once, repetition by repetition")
        return self


# Why a run stopped without a final event. The first three are the infrastructure failures
# of docs/protocol.md, section 10. "other" is a setup problem or a bug, such as a rejected
# key: no failure of the infrastructure and no result of the run.
Cause = Literal["provider_outage", "docker_failure", "host_crash", "other"]


class InterruptedRun(FrozenModel):
    """A run of a sweep that stopped without a final event, and why."""

    task_id: TaskId
    variant: VariantName
    repetition: Count
    start: Count  # the start number of the run
    run_id: StrictStr = Field(min_length=1)
    cause: Cause
    error: StrictStr  # the error's type and message, or what was found later
    recorded_at: StrictStr  # UTC, ISO 8601

    @property
    def voided(self) -> bool:
        """Say whether the run is voided: the first start, hit by an infrastructure failure.

        A second start is never voided. It is resumed until it has a final event.
        """
        return self.start == 1 and self.cause != "other"


class Interruptions(FrozenModel):
    """The content of `interrupted.json`, oldest first."""

    sweep_id: SweepId
    runs: list[InterruptedRun]


class CountedRun(FrozenModel):
    """The run that counts for one entry of the manifest."""

    task_id: TaskId
    variant: VariantName
    repetition: Count
    run_id: StrictStr = Field(min_length=1)


class SweepClosure(FrozenModel):
    """The record that closes a sweep: every entry has a run that counts."""

    sweep_id: SweepId
    manifest_sha256: Sha256
    head_seq: Count  # `seq` and `hash` of the last event when the sweep was closed
    head_hash: Sha256
    closed_at: StrictStr  # UTC, ISO 8601
    runs: list[CountedRun]  # one per entry of the manifest, in its order

    def matches(self, manifest: SweepManifest) -> bool:
        """Say whether `runs` names one run for each entry of `manifest`, in its order."""
        keys = [(run.task_id, run.variant, run.repetition) for run in self.runs]
        return keys == [entry_key(entry) for entry in manifest.entries]


def entry_order(
    task_ids: Sequence[int], variants: Sequence[str], repetitions: int, seed: int
) -> list[ManifestEntry]:
    """Return the entries of a sweep in the order they start.

    Repetition 1 of every task first, then repetition 2, and so on; within a repetition the
    tasks keep the order of their list. The variants of each task and repetition come in a
    random order drawn from `seed` (docs/protocol.md, section 10), so the same seed always
    gives the same order.
    """
    shuffle = random.Random(seed).shuffle
    entries = []
    for repetition in range(1, repetitions + 1):
        for task_id in task_ids:
            order = list(variants)
            shuffle(order)
            entries += [
                ManifestEntry(task_id=task_id, variant=variant, repetition=repetition)
                for variant in order
            ]
    return entries


def sweep_folder(state_dir: Path, sweep_id: str) -> Path:
    """Return the folder of a sweep. Raises `SweepFileError` for a malformed sweep id.

    The id is checked before the path is built, so no id can point outside the folder.
    """
    if not isinstance(sweep_id, str) or not re.fullmatch(SWEEP_ID_PATTERN, sweep_id):
        raise SweepFileError(
            f"{sweep_id!r} is not a sweep id; a sweep id looks like sweep-20261221T153000Z-1a2b3c4d"
        )
    return state_dir / SWEEPS_FOLDER / sweep_id


def read_manifest(state_dir: Path, sweep_id: str) -> tuple[SweepManifest, str]:
    """Read the manifest of a sweep once; return it with the SHA-256 of the bytes it was read from.

    Raises `SweepFileError` if it is missing or damaged.
    """
    path = sweep_folder(state_dir, sweep_id) / MANIFEST_FILE
    found = _load(path, SweepManifest)
    if found is None:
        raise SweepFileError(f"there is no {path.name} in {path.parent}")
    if found[0].sweep_id != sweep_id:
        raise SweepFileError(f"the manifest in the folder of {sweep_id} is of another sweep")
    return found


def load_manifest(state_dir: Path, sweep_id: str) -> SweepManifest:
    """Read the manifest of a sweep. Raises `SweepFileError` if it is missing or damaged."""
    return read_manifest(state_dir, sweep_id)[0]


def read_closure(state_dir: Path, sweep_id: str) -> tuple[SweepClosure, str] | None:
    """Read the closing record of a sweep once, or return None if the sweep is not closed.

    Returns the record with the SHA-256 of the bytes it was read from. Raises
    `SweepFileError` if the record is damaged or belongs to another sweep.
    """
    found = _load(sweep_folder(state_dir, sweep_id) / CLOSED_FILE, SweepClosure)
    if found is not None and found[0].sweep_id != sweep_id:
        raise SweepFileError(f"the closing record in the folder of {sweep_id} is of another sweep")
    return found


def load_closure(state_dir: Path, sweep_id: str) -> SweepClosure | None:
    """Read the closing record of a sweep, or return None if the sweep is not closed.

    Raises `SweepFileError` if the record is damaged or belongs to another sweep.
    """
    found = read_closure(state_dir, sweep_id)
    return None if found is None else found[0]


def load_interruptions(state_dir: Path, sweep_id: str) -> list[InterruptedRun]:
    """Return the interrupted runs recorded for a sweep, oldest first; none without the file."""
    found = _load(sweep_folder(state_dir, sweep_id) / INTERRUPTED_FILE, Interruptions)
    if found is None:
        return []
    if found[0].sweep_id != sweep_id:
        raise SweepFileError(f"{INTERRUPTED_FILE} in the folder of {sweep_id} is of another sweep")
    return found[0].runs


def write_manifest(state_dir: Path, manifest: SweepManifest) -> Path:
    """Create the folder of a new sweep, write its manifest and return the manifest's path.

    Raises `FileExistsError` if the folder exists already: a manifest is never replaced.
    """
    folder = sweep_folder(state_dir, manifest.sweep_id)
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.mkdir()
    return _write(folder / MANIFEST_FILE, manifest)


def add_interruption(state_dir: Path, sweep_id: str, run: InterruptedRun) -> None:
    """Add one interrupted run to the record of a sweep.

    The file is read and written again, so the caller holds the sweep's lock and lets one
    thread at a time in here.
    """
    runs = [*load_interruptions(state_dir, sweep_id), run]
    path = sweep_folder(state_dir, sweep_id) / INTERRUPTED_FILE
    _write(path, Interruptions(sweep_id=sweep_id, runs=runs))


def write_closure(state_dir: Path, closure: SweepClosure) -> Path:
    """Write the closing record of a sweep and return its path.

    Raises `FileExistsError` if the sweep is closed already: the record is never replaced.
    The caller holds the sweep's lock.
    """
    path = sweep_folder(state_dir, closure.sweep_id) / CLOSED_FILE
    if path.exists():
        raise FileExistsError(f"sweep {closure.sweep_id} is closed already: {path} exists")
    return _write(path, closure)


def _write(path: Path, model: FrozenModel) -> Path:
    """Write a sweep file as indented JSON, whole or not at all, and return its path."""
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(model.model_dump_json(indent=2) + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return path


def _load[Model: FrozenModel](path: Path, model: type[Model]) -> tuple[Model, str] | None:
    """Read a sweep file into `model`, or return None if there is no such file.

    The file is read once: the SHA-256 that is returned with the model is the hash of the
    very bytes the model was built from, so the two cannot be of different versions of the
    file. Raises `SweepFileError`, never quoting the file.
    """
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:  # a folder in its place, no permission to read it
        raise SweepFileError(f"{path.name} in {path.parent} cannot be read: {error}") from None
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:  # its repr holds bytes of the file
        raise SweepFileError(f"{path.name} in {path.parent} is not UTF-8 text") from None
    try:
        return model.model_validate_json(text), hashlib.sha256(content).hexdigest()
    except ValidationError as error:
        # Name the fields only: pydantic's message would quote the file.
        fields = sorted({_field_name(item) for item in error.errors()})
        raise SweepFileError(
            f"{path.name} in {path.parent} is damaged; check the fields {fields}"
        ) from None


def _field_name(error: Mapping[str, Any]) -> str:
    """Name the place of a validation error without any text from the file.

    An unknown key comes from the file, so its name is not repeated.
    """
    location = [str(part) for part in error["loc"]]
    if error["type"] == "extra_forbidden" and location:
        location[-1] = "(unknown field)"
    return ".".join(location) or "(whole file)"
