"""Sample the held-out, dev and extension task lists once and write them to splits/.

`devteam data freeze` calls `main`. Its only input is the result of the reference check
(`devteam preflight`, backlog B-08): the eligible task IDs. It handles task IDs only, never
task content, and reads no hidden data.

How the lists are drawn (docs/protocol.md, section 2):

- Every eligible task gets a draw key: the SHA-256 of `<SEED>:<task ID>`, in hex.
- Held-out: the 100 eligible tasks in MBPP's test range (IDs 11 to 510) with the lowest keys.
- Dev: the 30 eligible tasks in MBPP's train and validation ranges (IDs 511 to 974) with the
  lowest keys.
- Extension: every other eligible task, except MBPP's few-shot examples (IDs 1 to 10).

`SEED` is a constant, fixed before the real draw, and no option changes it. The draw uses no
random number generator and no `hash()`, so the lists do not depend on the order of the
input, the operating system, PYTHONHASHSEED or the Python version. A key can be checked by
hand: `printf '%s' 'GenAI_DSC120C_04 B-09:11' | shasum -a 256`.

Each list file holds its task IDs in ascending order, one per line, each line ending in
`\\n`. `SHA256SUMS` holds the hash of each list exactly as
`shasum -a 256 heldout_100.txt dev.txt extension.txt` prints it. CI compares the lists with
it (tests/unit/test_frozen_lists.py).

The command writes all four files or none. It refuses, and writes nothing, if any of the
four files exists already, if there is no reference check result, or if a range has too
few eligible tasks. `write_files` creates each file only if it does not exist, so not even
a file that appears while the command runs is overwritten. If a file cannot be written,
or the command is interrupted, the files written before it are removed again. A crash, an
interrupt in the instant between creating a file and noting it, or a second interrupt
during the cleanup can still leave files behind; the next run then refuses and names them.

`--folder` writes the four files into another folder instead of splits/. Drawing again into
an empty temporary folder must give the same bytes as the files in splits/ (backlog B-09).

Requirements (docs/requirements.md): D1, E1.
"""

import contextlib
import hashlib
import shlex
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from devteam.benchmark.public import SPLITS_DIR
from devteam.config import Settings
from devteam.scoring.preflight import PreflightError, PreflightResult, load_result

# Our group and the backlog item, nothing else, so that it is visibly not picked among several
# tries. Fixed in the pull request of the command, before the real draw, and never changed
# afterwards (AGENTS.md rule 7).
SEED = "GenAI_DSC120C_04 B-09"

MBPP_IDS = range(1, 975)  # every MBPP task ID
FEW_SHOT = range(1, 11)  # MBPP's few-shot examples, in no list
TEST_RANGE = range(11, 511)  # MBPP's test range: the held-out list
TRAIN_VALIDATION_RANGE = range(511, 975)  # MBPP's train and validation ranges: the dev list
HELDOUT_SIZE = 100
DEV_SIZE = 30

HELDOUT_FILE = "heldout_100.txt"
DEV_FILE = "dev.txt"
EXTENSION_FILE = "extension.txt"
RECORD_FILE = "SHA256SUMS"
FILES = (HELDOUT_FILE, DEV_FILE, EXTENSION_FILE, RECORD_FILE)  # in the order they are written


class FreezeError(Exception):
    """The lists cannot be drawn or written. The message holds no task content."""


@dataclass(frozen=True)
class FrozenLists:
    """The three task lists, each sorted by task ID."""

    heldout: tuple[int, ...]
    dev: tuple[int, ...]
    extension: tuple[int, ...]


def draw_key(task_id: int, seed: str = SEED) -> str:
    """Return the draw key of a task: the SHA-256 of `<seed>:<task ID>`, in hex."""
    return hashlib.sha256(f"{seed}:{task_id}".encode()).hexdigest()


def draw(candidates: Iterable[int], size: int, seed: str = SEED) -> list[int]:
    """Return the `size` candidates with the lowest draw keys, lowest key first."""
    ranked = sorted(set(candidates), key=lambda task_id: (draw_key(task_id, seed), task_id))
    if len(ranked) < size:
        raise FreezeError(f"{size} tasks are to be drawn from {len(ranked)}")
    return ranked[:size]


def describe(id_range: range) -> str:
    """Name a range of task IDs, for example "IDs 11 to 510"."""
    return f"IDs {id_range.start} to {id_range.stop - 1}"


def sample_lists(eligible: Iterable[int], seed: str = SEED) -> FrozenLists:
    """Draw the three lists from the eligible task IDs.

    Raises FreezeError if an ID is no MBPP task ID or a range has too few eligible tasks.
    """
    eligible = set(eligible)
    unknown = sorted(task_id for task_id in eligible if task_id not in MBPP_IDS)
    if unknown:
        raise FreezeError(
            f"these eligible IDs are not MBPP task IDs ({describe(MBPP_IDS)}): {unknown}"
        )
    drawn = {}
    for name, id_range, size in [
        ("held-out", TEST_RANGE, HELDOUT_SIZE),
        ("dev", TRAIN_VALIDATION_RANGE, DEV_SIZE),
    ]:
        candidates = [task_id for task_id in eligible if task_id in id_range]
        if len(candidates) < size:
            raise FreezeError(
                f"the {name} list needs {size} eligible tasks in {describe(id_range)}, "
                f"but there are {len(candidates)}"
            )
        drawn[name] = draw(candidates, size, seed)
    heldout, dev = set(drawn["held-out"]), set(drawn["dev"])
    extension = {task_id for task_id in eligible if task_id not in FEW_SHOT} - heldout - dev
    return FrozenLists(
        heldout=tuple(sorted(heldout)), dev=tuple(sorted(dev)), extension=tuple(sorted(extension))
    )


def list_file(task_ids: Sequence[int]) -> bytes:
    """Return the bytes of a list file: one task ID per line, each line ending in \\n."""
    return "".join(f"{task_id}\n" for task_id in task_ids).encode("ascii")


def file_contents(lists: FrozenLists) -> dict[str, bytes]:
    """Return the bytes of the four files by name: the three lists, then SHA256SUMS.

    A line of SHA256SUMS is `<hash>  <file name>`, as `shasum -a 256` prints it.
    """
    contents = {
        HELDOUT_FILE: list_file(lists.heldout),
        DEV_FILE: list_file(lists.dev),
        EXTENSION_FILE: list_file(lists.extension),
    }
    record = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in contents.items()
    )
    contents[RECORD_FILE] = record.encode("ascii")
    return contents


def existing_files(folder: Path) -> list[str]:
    """Return the names of the four files that exist in `folder`, a broken link included."""
    return [name for name in FILES if (folder / name).exists(follow_symlinks=False)]


def write_files(folder: Path, contents: Mapping[str, bytes]) -> None:
    """Create every file of `contents` in `folder`, in order, or none of them.

    Mode "xb" creates a file only if it does not exist yet. So an existing file is never
    overwritten, not even one that appeared after `main` checked the folder. If a file
    cannot be created or written, or the command is interrupted, the files this call created
    are removed and the error is raised again. An interrupt in the instant between creating
    a file and noting it, a second interrupt during the removal, or a file that cannot be
    removed can leave a file behind; `main` then names what is in the folder.
    """
    created: list[Path] = []
    try:
        for name, data in contents.items():
            path = folder / name
            with path.open("xb") as file:
                created.append(path)
                file.write(data)
    except BaseException:
        for path in created:
            with contextlib.suppress(OSError):  # try the others even if one cannot be removed
                path.unlink(missing_ok=True)
        raise


def _outcome(left: Sequence[str] = ()) -> str:
    """Say that nothing was written, or name the files that a failed write left behind."""
    if not left:
        return "Nothing was written."
    return (
        f"These files are in the folder now: {', '.join(left)}. If they are not committed, "
        "remove them before the next run."
    )


def _refuse(message: str, left: Sequence[str] = ()) -> int:
    """Print why the command stopped and return the failing exit code."""
    print(f"devteam data freeze: error: {message}", file=sys.stderr)
    print(_outcome(left), file=sys.stderr)
    return 1


def _stopped(left: Sequence[str] = ()) -> int:
    """Say that the command was interrupted and return its exit code."""
    print(f"devteam data freeze: stopped. {_outcome(left)}", file=sys.stderr)
    return 130


def _print_summary(
    result: PreflightResult, contents: Mapping[str, bytes], lists: FrozenLists, folder: Path
) -> None:
    """Say which reference check result was used and what was written. Prints no task IDs."""
    by_range = [
        sum(1 for task_id in result.eligible if task_id in id_range)
        for id_range in (FEW_SHOT, TEST_RANGE, TRAIN_VALIDATION_RANGE)
    ]
    print(
        f"Reference check of {result.finished_at:%Y-%m-%d %H:%M:%S} UTC: pool "
        f"{result.pool_size} tasks, {len(result.eligible)} eligible, sandbox image "
        f"{result.image or '(none)'}."
    )
    print(
        f"Eligible by range: {by_range[0]} in {describe(FEW_SHOT)} (not used), {by_range[1]} "
        f"in {describe(TEST_RANGE)}, {by_range[2]} in {describe(TRAIN_VALIDATION_RANGE)}."
    )
    print(f"Seed: {SEED!r}.")
    print(
        f"Written to {folder}: {HELDOUT_FILE} ({len(lists.heldout)} IDs), {DEV_FILE} "
        f"({len(lists.dev)} IDs), {EXTENSION_FILE} ({len(lists.extension)} IDs), {RECORD_FILE}:"
    )
    print(contents[RECORD_FILE].decode("ascii"), end="")
    if folder.resolve() == SPLITS_DIR.resolve():
        print(
            "Next: check them with `shasum -a 256 -c SHA256SUMS` in splits/, commit the four "
            "files in one commit, and record the commit and the hashes in PROGRESS.md."
        )
    else:
        print(
            "To compare them with the lists in splits/: "
            f"`diff -r -x README.md -x '.*' {shlex.quote(str(SPLITS_DIR))} "
            f"{shlex.quote(str(folder))}`."
        )


def main(folder: Path | None = None) -> int:
    """Run `devteam data freeze` and return the exit code.

    The files go to splits/ unless `folder` is given (`--folder`).
    """
    folder = SPLITS_DIR if folder is None else folder
    if not folder.is_dir():
        return _refuse(f"{folder} is not a folder")
    existing = existing_files(folder)
    if existing:
        partial = (
            ""
            if set(existing) == set(FILES)
            else " Not all four files are there, so they may be left from a run that stopped "
            "part-way: if they are not committed, remove them and run the command again."
        )
        return _refuse(
            f"{folder} already holds {', '.join(existing)}. The lists are drawn once and never "
            "replaced (AGENTS.md rule 7). To draw them again for a check, use `--folder` with "
            f"an empty folder.{partial}"
        )
    try:
        settings = Settings()
    except (ValueError, OSError) as error:  # an invalid value, or a .env that cannot be read
        return _refuse(f"could not read the settings: {error}")

    try:
        result = load_result(settings)
        lists = sample_lists(result.eligible)
        contents = file_contents(lists)
    except (PreflightError, FreezeError) as error:
        return _refuse(str(error))
    except OSError as error:  # result.json exists but cannot be read, for example its rights
        return _refuse(f"could not read the reference check result: {error}")
    except KeyboardInterrupt:
        return _stopped()

    try:
        write_files(folder, contents)
    except OSError as error:  # write_files removed what it could
        return _refuse(f"could not write the lists into {folder}: {error}", existing_files(folder))
    except KeyboardInterrupt:
        return _stopped(existing_files(folder))

    _print_summary(result, contents, lists, folder)
    return 0
