"""The frozen task lists in splits/ match their recorded hashes (backlog B-01).

The lists are sampled once and never changed (AGENTS.md rule 7). The freeze (backlog B-09)
commits them together with `splits/SHA256SUMS`, written by:

    cd splits && shasum -a 256 heldout_100.txt dev.txt extension.txt > SHA256SUMS

This test runs with every `uv run pytest`, locally and in CI. Before the freeze there are
no lists and no record, and it passes. Afterwards it fails if a list changed, if a list or
the record is missing, or if the record names another file.

The test reads the list files only to hash them. It never looks at a task.
"""

import hashlib
from pathlib import Path

SPLITS = Path(__file__).resolve().parents[2] / "splits"
LIST_NAMES = ("heldout_100.txt", "dev.txt", "extension.txt")
RECORD_NAME = "SHA256SUMS"


def frozen_list_problems(folder: Path) -> list[str]:
    """Return what is wrong with the lists in `folder`; an empty list means all is well."""
    record = folder / RECORD_NAME
    present = [name for name in LIST_NAMES if (folder / name).exists()]
    if not present and not record.exists():
        return []  # not frozen yet
    if not record.exists():
        return [f"{', '.join(present)} exist but {RECORD_NAME} is missing"]

    recorded = {}
    for line in record.read_text().splitlines():
        digest, name = line.split()
        recorded[name.lstrip("*")] = digest

    problems = [
        f"{RECORD_NAME} names {name}, which is not a task list"
        for name in recorded
        if name not in LIST_NAMES
    ]
    for name in LIST_NAMES:
        if name not in recorded:
            problems.append(f"{name} has no recorded hash")
        elif not (folder / name).exists():
            problems.append(f"{name} is recorded but the file is missing")
        elif hashlib.sha256((folder / name).read_bytes()).hexdigest() != recorded[name]:
            problems.append(f"{name} does not match its recorded hash")
    return problems


def write_frozen_lists(folder: Path) -> None:
    """Write three made-up lists and their record, as the freeze would."""
    lines = []
    for number, name in enumerate(LIST_NAMES):
        content = f"{number}1\n{number}2\n".encode()
        (folder / name).write_bytes(content)
        lines.append(f"{hashlib.sha256(content).hexdigest()}  {name}\n")
    (folder / RECORD_NAME).write_text("".join(lines))


def test_the_lists_in_the_repository_match_their_recorded_hashes() -> None:
    assert frozen_list_problems(SPLITS) == []


def test_a_folder_without_lists_is_not_frozen_yet(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Frozen task lists\n")

    assert frozen_list_problems(tmp_path) == []


def test_untouched_frozen_lists_pass(tmp_path: Path) -> None:
    write_frozen_lists(tmp_path)

    assert frozen_list_problems(tmp_path) == []


def test_a_changed_list_is_reported(tmp_path: Path) -> None:
    write_frozen_lists(tmp_path)
    with (tmp_path / "heldout_100.txt").open("a") as held_out:
        held_out.write("999\n")

    assert frozen_list_problems(tmp_path) == ["heldout_100.txt does not match its recorded hash"]


def test_lists_without_a_record_are_reported(tmp_path: Path) -> None:
    write_frozen_lists(tmp_path)
    (tmp_path / RECORD_NAME).unlink()

    assert frozen_list_problems(tmp_path) == [
        "heldout_100.txt, dev.txt, extension.txt exist but SHA256SUMS is missing"
    ]


def test_a_deleted_list_is_reported(tmp_path: Path) -> None:
    write_frozen_lists(tmp_path)
    (tmp_path / "dev.txt").unlink()

    assert frozen_list_problems(tmp_path) == ["dev.txt is recorded but the file is missing"]


def test_a_list_missing_from_the_record_is_reported(tmp_path: Path) -> None:
    write_frozen_lists(tmp_path)
    record = tmp_path / RECORD_NAME
    record.write_text("".join(record.read_text().splitlines(keepends=True)[:2]))

    assert frozen_list_problems(tmp_path) == ["extension.txt has no recorded hash"]


def test_a_record_that_names_another_file_is_reported(tmp_path: Path) -> None:
    write_frozen_lists(tmp_path)
    with (tmp_path / RECORD_NAME).open("a") as record:
        record.write(f"{'0' * 64}  notes.txt\n")

    assert frozen_list_problems(tmp_path) == [
        "SHA256SUMS names notes.txt, which is not a task list"
    ]
