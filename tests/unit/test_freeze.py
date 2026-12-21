"""`devteam data freeze` draws the three task lists once, the same way every time (backlog B-09).

All task IDs here are made up. Values written down in advance use the test seed, never the
real one, so no test shows the real draw before it is run. They pin the draw: if a new
Python version or a change of the code drew other lists, these tests fail. They were checked
once outside Python, in a shell (`comm` and the key sort need `LC_ALL=C`):

    key() { printf '%s' "test seed:$1" | shasum -a 256 | cut -c1-64; }
    rank() { while read -r i; do echo "$(key "$i") $i"; done | LC_ALL=C sort | cut -d' ' -f2; }
    seq 11 30 | rank | head -5                                   # 18 11 23 16 20
    { echo 3; echo 7; seq 11 4 510; seq 515 10 974; } > eligible
    awk '$1>=11 && $1<=510' eligible | rank | head -100 | sort -n > heldout_100.txt
    awk '$1>=511' eligible | rank | head -30 | sort -n > dev.txt
    awk '$1>=11' eligible | LC_ALL=C sort > all
    cat heldout_100.txt dev.txt | LC_ALL=C sort > drawn
    LC_ALL=C comm -23 all drawn | sort -n > extension.txt
    shasum -a 256 heldout_100.txt dev.txt extension.txt          # PINNED_RECORD
"""

import hashlib
import os
import random
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from devteam import cli
from devteam.benchmark import freeze, public
from devteam.config import Settings
from devteam.scoring import preflight

TEST_SEED = "test seed"
# Made-up eligible IDs: two few-shot examples, 125 in the test range, 46 in the train range.
ELIGIBLE = [3, 7, *range(11, 511, 4), *range(515, 975, 10)]
# The record of ELIGIBLE drawn with TEST_SEED, as `shasum -a 256` printed it.
PINNED_RECORD = (
    "1fc4e1fa5f4f532c27dd20442adcddd2d8d489f2f38416c22d050c713b3ece1a  heldout_100.txt\n"
    "a2abcd54cd3f82c7fcd2a818ec568631733c4778b1756bdcbbc9bfde05a2d4c2  dev.txt\n"
    "ac4ebdfa028b6eaedadc1a286319a44111e1aa28aa77ecca6b257dff3055daa4  extension.txt\n"
)


def write_check_result(eligible: list[int]) -> None:
    """Write a reference check result with these eligible IDs and one excluded task."""
    excluded = min(set(range(1, 976)) - set(eligible))
    result = preflight.PreflightResult(
        pool_size=len(eligible) + 1,
        eligible=sorted(eligible),
        excluded=[preflight.Exclusion(task_id=excluded, reason="reference_fails_plus")],
        runs_per_task=3,
        scoring_timeout_s=60.0,
        max_suite_s=20.0,
        image="devteam-sandbox:test@sha256:0",
        finished_at=datetime(2026, 12, 18, tzinfo=UTC),
    )
    preflight.write_result(result, preflight.result_folder(Settings()))


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A state folder with a check result of ELIGIBLE; returns an empty output folder."""
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(tmp_path / "state"))
    write_check_result(ELIGIBLE)
    output = tmp_path / "splits"
    output.mkdir()
    return output


def snapshot(folder: Path) -> dict[str, bytes]:
    """The names and bytes of every file in `folder`."""
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())}


def snapshot_names(folder: Path) -> list[str]:
    """The names of every entry in `folder`, broken links included."""
    return [path.name for path in folder.iterdir()]


# What goes into which list


def test_heldout_holds_100_eligible_ids_from_11_to_510() -> None:
    lists = freeze.sample_lists(ELIGIBLE)

    assert len(lists.heldout) == 100
    assert set(lists.heldout) <= set(ELIGIBLE)
    assert all(11 <= task_id <= 510 for task_id in lists.heldout)


def test_dev_holds_30_eligible_ids_from_511_to_974() -> None:
    lists = freeze.sample_lists(ELIGIBLE)

    assert len(lists.dev) == 30
    assert set(lists.dev) <= set(ELIGIBLE)
    assert all(511 <= task_id <= 974 for task_id in lists.dev)


def test_extension_holds_every_other_eligible_id_except_1_to_10() -> None:
    lists = freeze.sample_lists(ELIGIBLE)

    others = set(ELIGIBLE) - set(lists.heldout) - set(lists.dev)
    assert set(lists.extension) == {task_id for task_id in others if task_id > 10}


def test_the_three_lists_do_not_overlap() -> None:
    lists = freeze.sample_lists(ELIGIBLE)

    every = [*lists.heldout, *lists.dev, *lists.extension]
    assert len(every) == len(set(every)) == len(ELIGIBLE) - 2  # without IDs 3 and 7


def test_the_range_boundaries_are_10_11_510_511_and_974() -> None:
    # Exactly 100 eligible tasks in the test range and 30 in the train range: all are drawn,
    # so each boundary ID must land in its list, and ID 10 in none.
    heldout = [11, *range(412, 511)]
    dev = [511, *range(946, 975)]

    lists = freeze.sample_lists([1, 10, *heldout, *dev])

    assert lists == freeze.FrozenLists(heldout=tuple(heldout), dev=tuple(dev), extension=())


def test_the_draw_takes_the_lowest_keys() -> None:
    lists = freeze.sample_lists(ELIGIBLE, seed=TEST_SEED)

    test_range = [task_id for task_id in ELIGIBLE if 11 <= task_id <= 510]
    keys = sorted(freeze.draw_key(task_id, TEST_SEED) for task_id in test_range)
    assert {freeze.draw_key(task_id, TEST_SEED) for task_id in lists.heldout} == set(keys[:100])


# The same lists every time


def test_the_seed_is_fixed() -> None:
    # Changing the seed after the draw would make the lists a choice (AGENTS.md rule 7).
    assert freeze.SEED == "GenAI_DSC120C_04 B-09"


def test_a_draw_key_is_the_sha256_of_seed_and_id() -> None:
    expected = hashlib.sha256(b"test seed:11").hexdigest()

    assert freeze.draw_key(11, TEST_SEED) == expected


def test_the_draw_is_pinned() -> None:
    assert freeze.draw(range(11, 31), 5, seed=TEST_SEED) == [18, 11, 23, 16, 20]


def test_the_files_are_pinned() -> None:
    contents = freeze.file_contents(freeze.sample_lists(ELIGIBLE, seed=TEST_SEED))

    assert contents["SHA256SUMS"].decode() == PINNED_RECORD


def test_the_order_of_the_input_does_not_change_the_lists() -> None:
    shuffled = ELIGIBLE.copy()
    random.Random(1).shuffle(shuffled)

    assert freeze.sample_lists(shuffled) == freeze.sample_lists(ELIGIBLE)
    assert freeze.sample_lists(reversed(ELIGIBLE)) == freeze.sample_lists(ELIGIBLE)


def test_pythonhashseed_does_not_change_the_lists() -> None:
    script = (
        "import sys\n"
        "from devteam.benchmark import freeze\n"
        f"lists = freeze.sample_lists({ELIGIBLE!r}, seed={TEST_SEED!r})\n"
        "sys.stdout.write(freeze.file_contents(lists)['SHA256SUMS'].decode())\n"
    )
    outputs = []
    for hash_seed in ("0", "1"):
        result = subprocess.run(  # noqa: S603 - our own code, not model-written code
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": hash_seed},
        )
        outputs.append(result.stdout)

    assert outputs == [PINNED_RECORD, PINNED_RECORD]


def test_drawing_again_in_a_temporary_folder_gives_identical_files(
    state: Path, tmp_path: Path
) -> None:
    again = tmp_path / "again"
    again.mkdir()

    assert freeze.main(folder=state) == 0
    assert freeze.main(folder=again) == 0

    assert snapshot(again) == snapshot(state)
    assert sorted(snapshot(state)) == sorted(freeze.FILES)


# The files


def test_a_list_file_holds_one_id_per_line_in_ascending_order_with_unix_line_ends(
    state: Path,
) -> None:
    freeze.main(folder=state)

    for name in ("heldout_100.txt", "dev.txt", "extension.txt"):
        data = (state / name).read_bytes()
        assert re.fullmatch(rb"(\d+\n)+", data), name
        task_ids = [int(line) for line in data.splitlines()]
        assert task_ids == sorted(task_ids), name


def test_the_record_holds_the_hash_of_each_list_as_shasum_prints_it(state: Path) -> None:
    freeze.main(folder=state)

    expected = "".join(
        f"{hashlib.sha256((state / name).read_bytes()).hexdigest()}  {name}\n"
        for name in ("heldout_100.txt", "dev.txt", "extension.txt")
    )
    assert (state / "SHA256SUMS").read_text(encoding="ascii") == expected


def test_the_lists_load_back_as_written(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    freeze.main(folder=state)
    monkeypatch.setattr(public, "SPLITS_DIR", state)
    lists = freeze.sample_lists(ELIGIBLE)

    assert public.load_task_ids("heldout_100") == list(lists.heldout)
    assert public.load_task_ids("dev") == list(lists.dev)
    assert public.load_task_ids("extension") == list(lists.extension)


def test_the_output_names_the_check_result_the_counts_and_the_hashes(state: Path, capsys) -> None:
    freeze.main(folder=state)

    out = capsys.readouterr().out
    assert "Reference check of 2026-12-18 00:00:00 UTC: pool 174 tasks, 173 eligible" in out
    assert "devteam-sandbox:test@sha256:0" in out
    assert "2 in IDs 1 to 10 (not used), 125 in IDs 11 to 510, 46 in IDs 511 to 974" in out
    assert "heldout_100.txt (100 IDs), dev.txt (30 IDs), extension.txt (41 IDs)" in out
    assert (state / "SHA256SUMS").read_text() in out


def test_without_a_folder_the_lists_go_to_splits_and_the_next_steps_are_named(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(freeze, "SPLITS_DIR", state)

    assert freeze.main() == 0

    assert sorted(snapshot(state)) == sorted(freeze.FILES)
    assert (
        "Next: check them with `shasum -a 256 -c SHA256SUMS` in splits/" in capsys.readouterr().out
    )


# Refusals: each one writes nothing


@pytest.mark.parametrize("name", ["heldout_100.txt", "dev.txt", "extension.txt", "SHA256SUMS"])
def test_an_existing_file_is_never_overwritten(state: Path, name: str, capsys) -> None:
    (state / name).write_bytes(b"earlier\n")
    before = snapshot(state)

    assert freeze.main(folder=state) == 1

    assert snapshot(state) == before
    error = capsys.readouterr().err
    assert f"already holds {name}." in error
    assert "Nothing was written." in error
    # Fewer than four files can only be left from a run that stopped part-way.
    assert "stopped part-way" in error


def test_four_existing_files_are_refused_as_frozen_lists(state: Path, capsys) -> None:
    assert freeze.main(folder=state) == 0
    before = snapshot(state)

    assert freeze.main(folder=state) == 1

    assert snapshot(state) == before
    error = capsys.readouterr().err
    assert "drawn once and never replaced" in error
    assert "stopped part-way" not in error


def test_without_a_check_result_the_command_says_what_to_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(tmp_path / "empty"))
    output = tmp_path / "splits"
    output.mkdir()

    assert freeze.main(folder=output) == 1

    assert snapshot(output) == {}
    error = capsys.readouterr().err
    assert "devteam preflight" in error
    assert "Nothing was written." in error


@pytest.mark.parametrize(
    ("eligible", "message"),
    [
        (
            [*range(11, 110), *range(511, 541)],
            "the held-out list needs 100 eligible tasks in IDs 11 to 510, but there are 99",
        ),
        (
            [*range(11, 111), *range(511, 540)],
            "the dev list needs 30 eligible tasks in IDs 511 to 974, but there are 29",
        ),
    ],
    ids=["99 in the test range", "29 in the train range"],
)
def test_too_few_eligible_tasks_in_a_range_are_refused(
    state: Path, eligible: list[int], message: str, capsys
) -> None:
    write_check_result(eligible)

    assert freeze.main(folder=state) == 1

    assert snapshot(state) == {}
    assert message in capsys.readouterr().err


def test_a_check_result_that_cannot_be_read_is_refused(state: Path, capsys) -> None:
    result_file = preflight.result_folder(Settings()) / "result.json"
    result_file.unlink()
    result_file.mkdir()  # reading it fails with an OSError

    assert freeze.main(folder=state) == 1

    assert snapshot(state) == {}
    assert "could not read the reference check result" in capsys.readouterr().err


def test_an_id_outside_mbpp_is_refused(state: Path, capsys) -> None:
    write_check_result([*ELIGIBLE, 975])

    assert freeze.main(folder=state) == 1

    assert snapshot(state) == {}
    assert "not MBPP task IDs (IDs 1 to 974): [975]" in capsys.readouterr().err


def test_a_broken_link_counts_as_an_existing_file(state: Path, tmp_path: Path, capsys) -> None:
    (state / "dev.txt").symlink_to(tmp_path / "nowhere.txt")

    assert freeze.main(folder=state) == 1

    assert sorted(snapshot_names(state)) == ["dev.txt"]
    assert not (tmp_path / "nowhere.txt").exists()
    assert "already holds dev.txt." in capsys.readouterr().err  # found before any write


def test_a_missing_folder_is_refused(state: Path, tmp_path: Path, capsys) -> None:
    assert freeze.main(folder=tmp_path / "nowhere") == 1

    assert not (tmp_path / "nowhere").exists()
    assert "is not a folder" in capsys.readouterr().err


# All or nothing


class FailingFile:
    """A file opened for writing whose write fails with `error`."""

    def __init__(self, file, error: BaseException) -> None:
        self.file, self.error = file, error

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> None:
        self.file.close()

    def write(self, data: bytes) -> int:
        raise self.error


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [(OSError(28, "No space left on device"), 1), (KeyboardInterrupt(), 130)],
    ids=["disk full", "interrupted"],
)
def test_a_failed_write_leaves_none_of_the_four_files(
    state: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException, exit_code: int
) -> None:
    real_open = Path.open

    def open_failing_on_the_third_file(path: Path, *args, **kwargs):
        file = real_open(path, *args, **kwargs)
        return FailingFile(file, error) if path.name == "extension.txt" else file

    monkeypatch.setattr(Path, "open", open_failing_on_the_third_file)

    assert freeze.main(folder=state) == exit_code

    assert snapshot(state) == {}


def test_an_interrupt_before_writing_writes_nothing(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def interrupted(settings: Settings) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(freeze, "load_result", interrupted)

    assert freeze.main(folder=state) == 130

    assert snapshot(state) == {}
    assert "stopped. Nothing was written." in capsys.readouterr().err


@pytest.mark.parametrize(
    ("error", "exit_code", "message"),
    [
        (OSError(28, "No space left on device"), 1, "error: could not write the lists"),
        (KeyboardInterrupt(), 130, "stopped. These files are in the folder now"),
    ],
    ids=["disk full", "interrupted"],
)
def test_a_file_that_cannot_be_removed_is_named(
    state: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    error: BaseException,
    exit_code: int,
    message: str,
) -> None:
    real_open, real_unlink = Path.open, Path.unlink

    def open_failing_on_the_third_file(path: Path, *args, **kwargs):
        file = real_open(path, *args, **kwargs)
        return FailingFile(file, error) if path.name == "extension.txt" else file

    def unlink_failing_on_the_first_file(path: Path, *args, **kwargs) -> None:
        if path.name == "heldout_100.txt":
            raise PermissionError(13, "Permission denied")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_failing_on_the_third_file)
    monkeypatch.setattr(Path, "unlink", unlink_failing_on_the_first_file)

    assert freeze.main(folder=state) == exit_code

    assert sorted(snapshot(state)) == ["heldout_100.txt"]  # the others were still removed
    stderr = capsys.readouterr().err
    assert message in stderr
    assert "These files are in the folder now: heldout_100.txt." in stderr
    assert "Nothing was written." not in stderr


def test_a_file_that_appears_while_writing_is_kept_and_nothing_else_is_written(
    tmp_path: Path,
) -> None:
    (tmp_path / "SHA256SUMS").write_bytes(b"someone else's\n")
    contents = freeze.file_contents(freeze.sample_lists(ELIGIBLE))

    with pytest.raises(FileExistsError):
        freeze.write_files(tmp_path, contents)

    assert snapshot(tmp_path) == {"SHA256SUMS": b"someone else's\n"}


# The lists in the repository


def test_the_frozen_lists_are_the_draw_of_their_own_ids() -> None:
    # Before the freeze there is nothing to check; test_frozen_lists.py checks that the
    # four files come together. After it, the eligible IDs outside 1 to 10 are exactly the
    # IDs of the three lists, so anyone can redo the draw without the check result.
    if not freeze.existing_files(freeze.SPLITS_DIR):
        return
    task_ids = [
        task_id
        for name in ("heldout_100", "dev", "extension")
        for task_id in public.load_task_ids(name)
    ]

    expected = freeze.file_contents(freeze.sample_lists(task_ids))

    assert {name: (freeze.SPLITS_DIR / name).read_bytes() for name in expected} == expected


# The command line


@pytest.mark.parametrize(
    ("argv", "folder"),
    [(["data", "freeze"], None), (["data", "freeze", "--folder", "elsewhere"], Path("elsewhere"))],
)
def test_the_command_line_passes_the_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str], folder: Path | None
) -> None:
    # If the stand-in for `main` were ever bypassed, the real command would find no check
    # result and no splits/ of the repository, and refuse.
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(freeze, "SPLITS_DIR", tmp_path / "splits")
    seen = {}
    monkeypatch.setattr(freeze, "main", lambda **options: seen.update(options) or 0)

    assert cli.main(argv) == 0
    assert seen == {"folder": folder}
