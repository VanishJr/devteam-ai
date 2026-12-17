"""B-05: `devteam data split` writes public and hidden records and keeps them apart.

Every record here is made up: the real data is not available in CI, and assistants do not
read it (AGENTS.md rule 1). The code strings are only parsed with `ast`, never run.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import warnings
from pathlib import Path

import pyarrow
import pyarrow.parquet
import pytest

from devteam import cli
from devteam.benchmark import fetch, public, split
from devteam.benchmark.split import PlusTask, SanitizedTask
from devteam.config import REPO_ROOT
from devteam.domain.models import MAX_PARAMETER_CHARS, PublicTask
from devteam.scoring.hidden_store import HiddenRecord

ADD = '''def add_numbers(a: int, b: int = 0) -> int:
    """Add two numbers and give back their total."""
    return a + b
'''
REPEAT = """def _times(word, n):
    return word * n


def repeat_word(word, /, times=2, *, sep: str = "") -> str:
    return sep.join(_times(word, 1) for _ in range(times))
"""
SCRIPT = (
    "import numpy as np\n"
    "for a, b, expected in [(1, 2, 3)]:\n"
    "    assert add_numbers(a, b) == expected\n"
)

SANITIZED = {
    2: SanitizedTask(
        2, "Write a function that adds two numbers.", ["assert add_numbers(1, 2) == 3"], []
    ),
    3: SanitizedTask(
        3, "Write a function that repeats a word.", ["assert repeat_word('ab') == 'abab'"], []
    ),
    4: SanitizedTask(4, "Write a function that does nothing.", ["assert other(1) == 1"], []),
}
PLUS = [
    PlusTask(3, REPEAT, "assert repeat_word('x', 3) == 'xxx'\n"),
    PlusTask(2, ADD, SCRIPT),
    PlusTask(4, ADD, SCRIPT),  # the asserts call `other`, which the reference does not define
    PlusTask(9, ADD, SCRIPT),  # not in MBPP-sanitized
]


def numbered_markers():
    count = iter(range(1, 1000))
    return lambda: f"devteam-marker-{next(count):032x}"


# --- Raw files and settings for running the whole command ---


def made_up_raw_file(path, name: str) -> fetch.RawFile:
    data = path.read_bytes()
    return fetch.RawFile(
        name=name,
        url=f"https://example.invalid/{name}",
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """Made-up raw files in a temporary raw folder, and output folders next to it."""
    raw = tmp_path / "raw"
    raw.mkdir()
    sanitized_rows = [
        {
            "task_id": task.task_id,
            "prompt": task.text,
            "test_list": task.asserts,
            "test_imports": task.test_imports,
            "code": "not used",
            "source_file": "made up",
        }
        for task in SANITIZED.values()
    ]
    (raw / "sanitized.json").write_text(json.dumps(sanitized_rows), encoding="utf-8")
    plus_rows = [
        {"task_id": task.task_id, "code": task.reference, "test": task.test_script, "prompt": ""}
        for task in PLUS
    ]
    pyarrow.parquet.write_table(pyarrow.Table.from_pylist(plus_rows), raw / "plus.parquet")
    sources = (
        made_up_raw_file(raw / "sanitized.json", "sanitized.json"),
        made_up_raw_file(raw / "plus.parquet", "plus.parquet"),
    )
    monkeypatch.setattr(split, "SOURCES", sources)
    monkeypatch.setenv("DEVTEAM_RAW_DATA_DIR", str(raw))
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(tmp_path / "public"))
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(tmp_path / "hidden"))
    return tmp_path


def json_files(folder) -> dict[str, dict]:
    return {path.name: json.loads(path.read_text()) for path in sorted(folder.iterdir())}


def snapshot(folder) -> dict[str, bytes]:
    """Every file under `folder`, by its path inside the folder, with its bytes."""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def write_earlier_split(root) -> dict[str, dict[str, bytes]]:
    """Put the records of a made-up earlier split in place; return a snapshot of both.

    A split over them needs `--force`.
    """
    for name in ("public", "hidden"):
        (root / name).mkdir(exist_ok=True)
        (root / name / "77.json").write_text(f'{{"earlier": "{name}"}}')
    (root / "hidden" / "excluded.json").write_text("[]")
    return {name: snapshot(root / name) for name in ("public", "hidden")}


def entries(root) -> list[str]:
    return sorted(path.name for path in root.iterdir())


# --- Criterion: public and hidden records go to separate folders ---


def test_each_task_gets_a_public_and_a_hidden_record() -> None:
    # The folders themselves: test_the_command_splits_made_up_raw_files.
    result = split.split_records(SANITIZED, PLUS, marker=numbered_markers())

    assert [task.task_id for task in result.public] == [2, 3]
    assert [record.task_id for record in result.hidden] == [2, 3]
    first = result.public[0]
    assert first.text == "Write a function that adds two numbers."
    hidden = result.hidden[0]
    assert hidden.entry_point == "add_numbers"
    assert hidden.asserts == ["assert add_numbers(1, 2) == 3"]
    assert hidden.reference_solution.endswith(ADD)
    assert hidden.plus_test.endswith(SCRIPT)


def test_the_command_splits_made_up_raw_files(folders, capsys) -> None:
    exit_code = cli.main(["data", "split"])

    assert exit_code == 0, capsys.readouterr().err
    public_files = json_files(folders / "public")
    hidden_files = json_files(folders / "hidden")
    assert sorted(public_files) == ["2.json", "3.json"]
    assert sorted(hidden_files) == ["2.json", "3.json", "excluded.json"]
    for record in public_files.values():
        assert set(record) == {"task_id", "text", "signature"}  # PublicTask, nothing more
        PublicTask.model_validate(record)
    for name in ["2.json", "3.json"]:
        HiddenRecord.model_validate(hidden_files[name])


def test_written_public_records_load_through_the_public_module(folders) -> None:
    assert cli.main(["data", "split"]) == 0

    task = public.load_public_task(3)

    assert task.signature is not None
    assert task.signature.name == "repeat_word"


# --- Criterion: the signature comes from the reference solution, found with ast ---


def test_the_signature_comes_from_the_function_the_tests_call() -> None:
    result = split.split_records(SANITIZED, PLUS, marker=numbered_markers())

    signatures = {task.task_id: task.signature for task in result.public}
    assert signatures[2].name == "add_numbers"
    assert signatures[3].name == "repeat_word"  # not the helper _times that it calls


def test_annotations_and_docstrings_are_dropped_and_defaults_kept() -> None:
    result = split.split_records(SANITIZED, PLUS, marker=numbered_markers())

    signatures = {task.task_id: task.signature for task in result.public}
    assert signatures[2].parameters == ["a", "b=0"]
    assert signatures[3].parameters == ["word", "/", "times=2", "*", 'sep=""']
    assert "Add two numbers" not in json.dumps([task.model_dump() for task in result.public])


@pytest.mark.parametrize(
    ("source", "parameters"),
    [
        ("def f(*args, key=None, **options): pass", ["*args", "key=None", "**options"]),
        ("def f(items: list[int] = [1, 2]) -> None: pass", ["items=[1, 2]"]),
        ("def f(a, b, /): pass", ["a", "b", "/"]),
    ],
)
def test_every_kind_of_parameter_is_written_as_in_the_def_line(source, parameters) -> None:
    function = split.find_entry_point(source, ["assert f(1)"])

    assert split.parameters_of(function, source) == parameters


# --- Criterion: tasks without a signature are excluded with a reason; the count is reported ---


@pytest.mark.parametrize(
    ("reference", "asserts", "reason"),
    [
        ("def f(:\n", ["assert f(1) == 1"], "the reference solution does not parse"),
        (ADD, ["assert other(1) == 1"], "the tests call no top-level function"),
        (
            ADD + "\ndef f(x):\n    return x\n",
            ["assert add_numbers(f(1), 1) == 2"],
            "more than one",
        ),
        (ADD, ["assert add_numbers(1, 2 == 3"], "an original assert does not parse"),
        (
            "class Box:\n    def add_numbers(self):\n        pass\n",
            ["assert add_numbers()"],
            "no top",
        ),
        (
            f'def add_numbers(a, b="{"x" * MAX_PARAMETER_CHARS}"):\n    return a + b\n',
            ["assert add_numbers(1, 2) == 3"],
            "the signature is not a valid def line",
        ),
    ],
)
def test_tasks_without_a_signature_are_excluded_with_a_reason(reference, asserts, reason) -> None:
    sanitized = {5: SanitizedTask(5, "Made-up task.", asserts, [])}

    result = split.split_records(sanitized, [PlusTask(5, reference, SCRIPT)])

    assert result.public == [] and result.hidden == []
    assert len(result.excluded) == 1
    assert result.excluded[0].task_id == 5
    assert reason in result.excluded[0].reason


def test_a_task_with_an_empty_text_is_excluded() -> None:
    sanitized = {2: SanitizedTask(2, "", ["assert add_numbers(1, 2) == 3"], [])}

    result = split.split_records(sanitized, [PlusTask(2, ADD, SCRIPT)])

    assert result.public == [] and result.hidden == []
    assert [(item.task_id, item.reason) for item in result.excluded] == [
        (2, "the public record is not valid")
    ]


def test_a_task_missing_from_mbpp_sanitized_is_excluded() -> None:
    result = split.split_records(SANITIZED, PLUS)

    assert {item.task_id: item.reason for item in result.excluded} == {
        4: "the tests call no top-level function of the reference solution",
        9: "the task is not in MBPP-sanitized",
    }


def test_the_command_reports_the_counts(folders, capsys) -> None:
    assert cli.main(["data", "split"]) == 0

    output = capsys.readouterr().out
    assert "Read 4 MBPP+ tasks and 3 MBPP-sanitized tasks." in output
    assert "Wrote 2 public records" in output
    assert "Excluded 2 task(s)" in output
    assert "   1  the task is not in MBPP-sanitized" in output
    excluded = json.loads((folders / "hidden" / "excluded.json").read_text())
    assert [item["task_id"] for item in excluded] == [4, 9]


# --- Criterion: every hidden record gets a unique random marker line ---


def test_every_hidden_record_has_its_own_marker() -> None:
    result = split.split_records(SANITIZED, PLUS)  # the real, random markers

    markers = [record.marker for record in result.hidden]
    assert len(set(markers)) == len(markers)
    for record in result.hidden:
        assert re.fullmatch(r"devteam-marker-[0-9a-f]{32}", record.marker)
        assert record.reference_solution.startswith(f"# {record.marker}\n")
        assert record.plus_test.startswith(f"# {record.marker}\n")


def test_a_new_split_draws_new_markers() -> None:
    first = split.split_records(SANITIZED, PLUS)
    second = split.split_records(SANITIZED, PLUS)

    assert {r.marker for r in first.hidden}.isdisjoint({r.marker for r in second.hidden})


# --- Criterion: the command checks its own output ---


def public_json(text: str, **extra) -> str:
    record = {"task_id": 2, "text": text, "signature": None} | extra
    return json.dumps(record)


@pytest.mark.parametrize(
    ("public_text", "problem"),
    [
        (public_json("Add.", tests=["assert add_numbers(1, 2) == 3"]), "not exactly the fields"),
        (json.dumps({"task_id": 2, "text": "Add."}), "not exactly the fields"),
        (public_json("Add.\nassert add_numbers(9, 9) == 18"), "starts with assert"),
        (public_json("Add. devteam-marker-" + "0" * 32), "a leak marker"),
        (public_json("Add, like: assert add_numbers(1, 2) == 3."), "a line of a hidden test"),
        (public_json("Hint: return a + b if a > 0 else b"), None),  # not a hidden line
        (public_json("Add.\nassertions are welcome."), None),  # the word, not a statement
        (public_json("Add, as in  return a + b  only."), None),  # under 20 characters
        (public_json("Add two numbers and give back their total."), None),  # docstring, not code
    ],
    ids=[
        "test field",
        "missing field",
        "assert",
        "marker",
        "hidden test line",
        "clean",
        "word assertion",
        "short",
        "docstring",
    ],
)
def test_the_self_check_rejects_tests_solutions_and_markers(public_text, problem) -> None:
    result = split.split_records(SANITIZED, PLUS, marker=numbered_markers())

    problems = split.public_record_problems({2: public_text}, result.hidden)

    if problem is None:
        assert problems == []
    else:
        assert len(problems) == 1
        assert problems[0].startswith("task 2: ")
        assert problem in problems[0]


def test_the_self_check_finds_a_line_of_the_reference_solution() -> None:
    reference = "def add_numbers(a, b):\n    total_of_both_numbers = a + b\n    return total\n"
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json("Add: total_of_both_numbers = a + b")}, result.hidden
    )

    assert problems == ["task 2: a line of a hidden test or reference solution"]


def test_only_the_signature_lines_of_the_reference_may_appear_in_public_text() -> None:
    reference = (
        "def add_numbers(\n"
        "    first_number,\n"
        "    second_number_to_add=0\n"  # 20 characters or more, and no comma
        "):\n"
        "    total_of_both_numbers = first_number + second_number_to_add\n"
        "    return total_of_both_numbers\n"
    )
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])
    body_line = "total_of_both_numbers = first_number + second_number_to_add"

    public_record = result.public[0].model_dump_json()
    leaking_record = public_json(f"Add, like {body_line} does.")

    assert result.public[0].signature.parameters == ["first_number", "second_number_to_add=0"]
    assert split.public_record_problems({2: public_record}, result.hidden) == []
    assert split.public_record_problems({2: leaking_record}, result.hidden) == [
        "task 2: a line of a hidden test or reference solution"
    ]


def test_a_decorator_in_the_body_of_the_entry_point_is_still_checked() -> None:
    reference = (
        "import functools\n"
        "def add_numbers(a, b):\n"
        "    @functools.lru_cache(maxsize=None)\n"
        "    def total(x, y):\n"
        "        return x + y\n"
        "    return total(a, b)\n"
    )
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json("Add, with @functools.lru_cache(maxsize=None) on top.")}, result.hidden
    )

    assert problems == ["task 2: a line of a hidden test or reference solution"]


@pytest.mark.parametrize("character", ["\u2028", "\x0c", "\x85"], ids=["U+2028", "FF", "NEL"])
def test_line_breaks_inside_strings_do_not_shift_the_checked_lines(character) -> None:
    # Python does not end a line at these characters; str.splitlines() does.
    reference = (
        f'NOTE = "first{character}second"\n'
        "LOOKUP_TABLE_OF_ANSWERS = {1: 2}\n"
        "def add_numbers(a, b):\n"
        "    return a + b\n"
    )
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json("Add, using LOOKUP_TABLE_OF_ANSWERS = {1: 2} here.")}, result.hidden
    )

    assert problems == ["task 2: a line of a hidden test or reference solution"]


@pytest.mark.parametrize("line_end", ["\r", "\r\n"], ids=["CR", "CRLF"])
def test_a_reference_with_other_line_ends_is_checked_line_by_line(line_end) -> None:
    # The hidden line is line 2 and the def line is line 3. Counting CRLF as two line ends
    # would make the hidden line line 3, and it would be skipped as the signature.
    reference = line_end.join(
        [
            "x = 0",
            "LOOKUP_TABLE_OF_ANSWERS = {1: 2}",
            "def add_numbers(a, b):",
            "    return a + b",
            "",
        ]
    )
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json("Add, using LOOKUP_TABLE_OF_ANSWERS = {1: 2} here.")}, result.hidden
    )

    assert problems == ["task 2: a line of a hidden test or reference solution"]


def test_the_self_check_finds_a_line_of_the_tasks_own_test_script() -> None:
    result = split.split_records(SANITIZED, PLUS, marker=numbered_markers())

    problems = split.public_record_problems(
        {2: public_json("Add, as in for a, b, expected in [(1, 2, 3)]: and so on.")},
        result.hidden,
    )

    assert problems == ["task 2: a line of a hidden test or reference solution"]


@pytest.mark.parametrize(
    "line_of_task_3",
    [
        "assert repeat_word('ab') == 'abab'",  # an original assert
        "return sep.join(_times(word, 1) for _ in range(times))",  # a reference line
    ],
    ids=["assert", "reference line"],
)
def test_the_self_check_finds_hidden_lines_of_every_task(line_of_task_3) -> None:
    result = split.split_records(SANITIZED, PLUS, marker=numbered_markers())

    problems = split.public_record_problems(
        {2: public_json(f"Add, unlike {line_of_task_3} in another task.")}, result.hidden
    )

    assert problems == ["task 2: a line of a hidden test or reference solution"]


def test_the_self_check_finds_each_line_of_a_multi_line_assert() -> None:
    asserts = ["assert add_numbers(\n    100000000000000000001, 2\n) == 100000000000000000003"]
    sanitized = {2: SanitizedTask(2, "Add.", asserts, [])}
    result = split.split_records(sanitized, [PlusTask(2, ADD, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json("Add, as in 100000000000000000001, 2 for example.")}, result.hidden
    )

    assert problems == ["task 2: a line of a hidden test or reference solution"]


def test_the_self_check_finds_an_import_line_of_the_tests() -> None:
    imports = ["from itertools import combinations_with_replacement"]
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], imports)}
    result = split.split_records(sanitized, [PlusTask(2, ADD, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json("Add. Hint: from itertools import combinations_with_replacement")},
        result.hidden,
    )

    assert problems == ["task 2: a line of a hidden test or reference solution"]


@pytest.mark.parametrize(
    ("line", "found"),
    [("TABLE = [1, 2, 3,4]", False), ("TABLE = [1, 2, 3, 4]", True)],
    ids=["19 characters", "20 characters"],
)
def test_a_hidden_line_counts_from_20_characters(line, found) -> None:
    assert len(line) == (20 if found else 19)  # the limit of the protocol, section 9
    reference = f"{line}\ndef add_numbers(a, b):\n    return a + b\n"
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json(f"Add, using {line} here.")}, result.hidden
    )

    assert problems == (["task 2: a line of a hidden test or reference solution"] if found else [])


@pytest.mark.parametrize(
    ("reference", "hidden_line"),
    [
        (
            "def add_numbers(a, b):\n"
            "    if a:\n"
            '        "LOOKUP_TABLE_OF_ANSWERS = {1: 2}"\n'
            "    return a + b\n",
            '"LOOKUP_TABLE_OF_ANSWERS = {1: 2}"',
        ),
        (
            "def add_numbers(a, b):\n"
            '    "Add."; LOOKUP_TABLE_OF_ANSWERS = {1: 2}\n'
            "    return a + b\n",
            '"Add."; LOOKUP_TABLE_OF_ANSWERS = {1: 2}',
        ),
        (
            'def add_numbers(a, b): "Add."; return a + b + 100000000000\n',
            'def add_numbers(a, b): "Add."; return a + b + 100000000000',
        ),
    ],
    ids=[
        "string at the start of an if block",
        "code on the line of a docstring",
        "docstring on the def line",
    ],
)
def test_only_lines_that_hold_nothing_but_a_docstring_are_left_out(reference, hidden_line) -> None:
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json(f"Add, using {hidden_line} here.")}, result.hidden
    )

    assert problems == ["task 2: a line of a hidden test or reference solution"]


def test_comment_lines_of_a_reference_are_not_hidden_code() -> None:
    # Below the first statement: lines between the def line and it are signature lines.
    reference = (
        "def add_numbers(a, b):\n"
        "    total = a + b\n"
        "    # Give back their total as a number.\n"
        "    return total\n"
    )
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json("Add. # Give back their total as a number.")}, result.hidden
    )

    assert problems == []


def test_the_lines_of_a_docstring_are_not_hidden_code() -> None:
    reference = (
        "def add_numbers(a, b):\n"
        '    """Add two numbers.\n'
        "\n"
        "    Give back their total as a number.\n"
        '    """\n'
        "    return a + b\n"
    )
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])

    problems = split.public_record_problems(
        {2: public_json("Add. Give back their total as a number.")}, result.hidden
    )

    assert problems == []


def test_a_reference_that_makes_python_warn_is_split_all_the_same() -> None:
    # A backslash escape that Python does not know, in a plain string, makes it warn. With
    # warnings turned into errors (python -W error), parsing would fail and exclude the task.
    reference = 'def add_numbers(a, b):\n    PATTERN = "\\d+"\n    return a + b\n'
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        result = split.split_records(sanitized, [PlusTask(2, reference, SCRIPT)])
        lines = split.code_lines(reference, "add_numbers")

    assert [record.task_id for record in result.hidden] == [2]
    assert result.excluded == []
    assert lines == ['PATTERN = "\\d+"', "return a + b"]  # the def line is still skipped


def test_nothing_is_written_when_the_self_check_fails(folders, monkeypatch, capsys) -> None:
    leaking = dict(SANITIZED)
    asserts = ["assert add_numbers(1, 2) == 3"]
    leaking[2] = SanitizedTask(2, "Add.\nassert add_numbers(1, 2) == 3", asserts, [])
    monkeypatch.setattr(split, "read_sanitized", lambda path: leaking)

    exit_code = cli.main(["data", "split"])

    error = capsys.readouterr().err
    assert exit_code == 1
    assert "self-check found 2 problem(s)" in error
    assert "task 2: a line that starts with assert" in error
    assert "task 2: a line of a hidden test or reference solution" in error
    assert "add_numbers(1, 2)" not in error  # the message never shows content
    assert not (folders / "public").exists()
    assert not (folders / "hidden").exists()


def test_a_new_split_leaves_no_record_of_an_earlier_one(folders, monkeypatch) -> None:
    (folders / "public").mkdir()
    (folders / "public" / "77.json").write_text("{}")

    assert cli.main(["data", "split"]) == 0

    assert sorted(path.name for path in (folders / "public").iterdir()) == ["2.json", "3.json"]
    assert entries(folders) == ["hidden", "public", "raw"]  # no .split- folder stays behind


# --- Running the split again: earlier markers are not replaced silently ---


@pytest.mark.parametrize(
    "public_records", [True, False], ids=["public records too", "public folder gone"]
)
@pytest.mark.parametrize("earlier", ["77.json", "excluded.json"])
def test_a_split_refuses_to_replace_hidden_records_without_force(
    folders, capsys, earlier, public_records
) -> None:
    (folders / "hidden").mkdir()
    (folders / "hidden" / earlier).write_text('{"earlier": "hidden"}')
    if public_records:  # without them: the public folder was removed to be made again
        (folders / "public").mkdir()
        (folders / "public" / "77.json").write_text('{"earlier": "public"}')
    before, names_before = snapshot(folders), entries(folders)

    assert cli.main(["data", "split"]) == 1

    output = capsys.readouterr()
    assert "holds the hidden records of an earlier split" in output.err
    assert "leak audit" in output.err
    assert "run the same command again with `--force`" in output.err  # keeps its other flags
    assert "Wrote" not in output.out
    assert snapshot(folders) == before
    assert entries(folders) == names_before  # no .split- folder either


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need extra rights on Windows")
def test_a_symlinked_hidden_folder_that_holds_records_is_refused_too(folders, capsys) -> None:
    (folders / "elsewhere").mkdir()
    (folders / "elsewhere" / "77.json").write_text('{"earlier": "hidden"}')
    (folders / "hidden").symlink_to(folders / "elsewhere", target_is_directory=True)
    before, names_before = snapshot(folders / "elsewhere"), entries(folders)

    assert cli.main(["data", "split"]) == 1

    output = capsys.readouterr()
    assert "holds the hidden records of an earlier split" in output.err
    assert "Wrote" not in output.out
    assert (folders / "hidden").is_symlink()
    assert snapshot(folders / "elsewhere") == before
    assert entries(folders) == names_before  # no public/ and no .split- folder


def test_the_refusal_comes_before_the_raw_files_are_read(folders, capsys) -> None:
    write_earlier_split(folders)
    (folders / "raw" / "sanitized.json").write_text("[]")  # would fail its checksum

    assert cli.main(["data", "split"]) == 1

    error = capsys.readouterr().err
    assert "--force" in error
    assert "data fetch" not in error


@pytest.mark.parametrize(
    "kind",
    [
        "folder",
        pytest.param(
            "link",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="symbolic links need extra rights on Windows"
            ),
        ),
    ],
)
def test_a_folder_or_link_named_like_a_record_is_not_an_earlier_record(
    folders, capsys, kind
) -> None:
    (folders / "hidden").mkdir()
    if kind == "folder":
        (folders / "hidden" / "5.json").mkdir()
    else:
        (folders / "mine.txt").write_text("somebody else's file")
        (folders / "hidden" / "5.json").symlink_to(folders / "mine.txt")

    assert cli.main(["data", "split"]) == 1

    error = capsys.readouterr().err
    assert "files that the split did not write" in error  # refused for what it is
    assert "earlier split" not in error


def test_force_replaces_the_records_of_an_earlier_split(folders, capsys) -> None:
    write_earlier_split(folders)

    assert cli.main(["data", "split", "--force"]) == 0, capsys.readouterr().err

    assert entries(folders / "public") == ["2.json", "3.json"]
    assert entries(folders / "hidden") == ["2.json", "3.json", "excluded.json"]
    assert entries(folders) == ["hidden", "public", "raw"]


@pytest.mark.parametrize(
    ("folder", "record"),
    [(None, None), ("hidden", None), ("public", "77.json")],
    ids=["no folders", "empty hidden folder", "public records only"],
)
def test_a_split_needs_no_force_while_the_hidden_folder_holds_no_records(
    folders, capsys, folder, record
) -> None:
    if folder is not None:
        (folders / folder).mkdir()
    if record is not None:
        (folders / folder / record).write_text("{}")

    assert cli.main(["data", "split"]) == 0, capsys.readouterr().err

    assert entries(folders / "hidden") == ["2.json", "3.json", "excluded.json"]


@pytest.mark.parametrize(
    "foreign",
    [
        "public/notes.txt",
        "hidden/.DS_Store",
        "public/train.json",
        "public/excluded.json",  # the split writes excluded.json only into the hidden folder
        "hidden/5.json/notes.txt",  # a folder named like a task record
    ],
)
def test_no_folder_is_replaced_if_either_holds_files_the_split_did_not_write(
    folders, capsys, foreign
) -> None:
    write_earlier_split(folders)
    (folders / foreign).parent.mkdir(exist_ok=True)
    (folders / foreign).write_text("mine")
    before = {name: snapshot(folders / name) for name in ("public", "hidden")}

    assert cli.main(["data", "split", "--force"]) == 1

    assert "files that the split did not write" in capsys.readouterr().err
    assert {name: snapshot(folders / name) for name in ("public", "hidden")} == before
    assert entries(folders) == ["hidden", "public", "raw"]


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need extra rights on Windows")
def test_a_symlink_named_like_a_task_record_is_not_taken_over(folders, capsys) -> None:
    write_earlier_split(folders)
    (folders / "mine.txt").write_text("somebody else's file")
    (folders / "public" / "5.json").symlink_to(folders / "mine.txt")

    assert cli.main(["data", "split", "--force"]) == 1

    assert "files that the split did not write" in capsys.readouterr().err
    assert (folders / "public" / "5.json").is_symlink()
    assert (folders / "mine.txt").read_text() == "somebody else's file"


def test_no_folder_is_replaced_if_writing_a_new_folder_fails(folders, monkeypatch, capsys) -> None:
    before = write_earlier_split(folders)
    write_text = Path.write_text

    def fail_in_the_hidden_work_folder(self, *args, **kwargs):
        if ".hidden.split-" in str(self):
            raise OSError("made-up disk error")
        return write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_in_the_hidden_work_folder)

    assert cli.main(["data", "split", "--force"]) == 1

    assert "made-up disk error" in capsys.readouterr().err
    assert {name: snapshot(folders / name) for name in ("public", "hidden")} == before
    assert entries(folders) == ["hidden", "public", "raw"]


def rename_that_fails_to_move_the_new_hidden_folder_in(root):
    rename = Path.rename

    def fake(self, target):
        moving_in = self.name.startswith(".hidden.split-new-")
        if moving_in and Path(target).resolve() == (root / "hidden").resolve():
            raise OSError("made-up rename error")
        return rename(self, target)

    return fake


def test_a_failed_swap_leaves_both_folders_as_they_were(folders, monkeypatch, capsys) -> None:
    before = write_earlier_split(folders)  # the public folder is replaced first
    monkeypatch.setattr(Path, "rename", rename_that_fails_to_move_the_new_hidden_folder_in(folders))

    assert cli.main(["data", "split", "--force"]) == 1

    assert "made-up rename error" in capsys.readouterr().err
    assert {name: snapshot(folders / name) for name in ("public", "hidden")} == before
    assert entries(folders) == ["hidden", "public", "raw"]


def test_an_interrupt_while_cleaning_up_after_a_failed_swap_still_restores_both_folders(
    folders, monkeypatch
) -> None:
    before = write_earlier_split(folders)
    monkeypatch.setattr(Path, "rename", rename_that_fails_to_move_the_new_hidden_folder_in(folders))
    rmtree = shutil.rmtree

    def interrupt_while_removing_the_new_public_folder(path, *args, **kwargs):
        if Path(path).name.startswith(".public.split-new-"):
            raise KeyboardInterrupt
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", interrupt_while_removing_the_new_public_folder)

    with pytest.raises(KeyboardInterrupt):
        cli.main(["data", "split", "--force"])

    assert {name: snapshot(folders / name) for name in ("public", "hidden")} == before


def test_old_records_that_cannot_be_removed_are_reported_after_a_complete_split(
    folders, monkeypatch, capsys
) -> None:
    write_earlier_split(folders)
    rmtree = shutil.rmtree

    def keep_the_old_public_folder(path, *args, ignore_errors=False, **kwargs):
        if Path(path).name.startswith(".public.split-old-"):
            if not ignore_errors:
                raise OSError("made-up removal error")
            return None  # removing it failed, and the error was ignored
        return rmtree(path, *args, ignore_errors=ignore_errors, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", keep_the_old_public_folder)

    assert cli.main(["data", "split", "--force"]) == 0

    error = capsys.readouterr().err
    assert "the split is complete, but the earlier records in" in error
    assert "do not commit or share it: it may hold hidden records" in error
    assert ".public.split-old-" in error
    assert entries(folders / "public") == ["2.json", "3.json"]
    assert entries(folders / "hidden") == ["2.json", "3.json", "excluded.json"]
    left = [name for name in entries(folders) if name.startswith(".")]
    assert len(left) == 1 and left[0].startswith(".public.split-old-")

    assert cli.main(["data", "split", "--force"]) == 1  # the next split refuses until it is removed

    error = capsys.readouterr().err
    assert "folders that an earlier split left behind" in error
    assert left[0] in error


def test_an_interrupt_right_after_a_swap_leaves_both_folders_as_they_were(
    folders, monkeypatch
) -> None:
    before = write_earlier_split(folders)
    rename = Path.rename

    def interrupt_after_moving_the_new_public_folder_in(self, target):
        moved = rename(self, target)
        if self.name.startswith(".public.split-new-"):
            raise KeyboardInterrupt
        return moved

    monkeypatch.setattr(Path, "rename", interrupt_after_moving_the_new_public_folder_in)

    with pytest.raises(KeyboardInterrupt):
        cli.main(["data", "split", "--force"])

    assert {name: snapshot(folders / name) for name in ("public", "hidden")} == before
    assert entries(folders) == ["hidden", "public", "raw"]


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: -1)() == 0,
    reason="needs POSIX permissions that apply to the user running the tests",
)
def test_a_folder_that_cannot_be_written_to_is_refused(folders, capsys) -> None:
    before = write_earlier_split(folders)
    (folders / "hidden").chmod(0o555)
    try:
        exit_code = cli.main(["data", "split", "--force"])
    finally:
        (folders / "hidden").chmod(0o755)

    assert exit_code == 1
    assert "cannot be written to" in capsys.readouterr().err
    assert {name: snapshot(folders / name) for name in ("public", "hidden")} == before
    assert entries(folders) == ["hidden", "public", "raw"]


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need extra rights on Windows")
def test_a_symlinked_output_folder_is_replaced_where_it_points(folders) -> None:
    (folders / "elsewhere").mkdir()
    (folders / "elsewhere" / "77.json").write_text("{}")
    (folders / "public").symlink_to(folders / "elsewhere", target_is_directory=True)

    assert cli.main(["data", "split"]) == 0

    assert (folders / "public").is_symlink()
    assert entries(folders / "elsewhere") == ["2.json", "3.json"]
    assert entries(folders) == ["elsewhere", "hidden", "public", "raw"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_a_replaced_folder_keeps_its_permissions(folders) -> None:
    write_earlier_split(folders)
    (folders / "hidden").chmod(0o710)  # a mode that no usual umask gives a new folder

    assert cli.main(["data", "split", "--force"]) == 0

    assert stat.S_IMODE((folders / "hidden").stat().st_mode) == 0o710


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_a_new_folder_is_private_while_it_is_written(folders, monkeypatch) -> None:
    write_earlier_split(folders)
    write_text = Path.write_text
    modes = set()

    def note_the_mode_of_the_new_hidden_folder(self, *args, **kwargs):
        if self.parent.name.startswith(".hidden.split-new-"):
            modes.add(stat.S_IMODE(self.parent.stat().st_mode))
        return write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", note_the_mode_of_the_new_hidden_folder)
    previous_umask = os.umask(0o022)  # with it, a new folder is readable by everyone
    try:
        exit_code = cli.main(["data", "split", "--force"])
    finally:
        os.umask(previous_umask)

    assert exit_code == 0
    assert modes == {0o700}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_folders_of_a_first_split_get_the_default_permissions(folders) -> None:
    previous_umask = os.umask(0o022)
    try:
        exit_code = cli.main(["data", "split"])
    finally:
        os.umask(previous_umask)

    assert exit_code == 0
    modes = {name: stat.S_IMODE((folders / name).stat().st_mode) for name in ("public", "hidden")}
    assert modes == {"public": 0o755, "hidden": 0o755}


@pytest.mark.parametrize("hidden_is_there", [True, False], ids=["hidden there", "hidden gone"])
def test_leftovers_of_an_unfinished_split_are_refused(folders, capsys, hidden_is_there) -> None:
    write_earlier_split(folders)
    if not hidden_is_there:  # killed between the renames: the leftover is the only copy
        shutil.rmtree(folders / "hidden")
    leftovers = [".public.split-new-0123456789abcdef", ".hidden.split-old-0123456789abcdef"]
    for name in leftovers:
        (folders / name).mkdir()
        (folders / name / "2.json").write_text('{"earlier": "only copy"}')
    before = snapshot(folders)

    assert cli.main(["data", "split", "--force"]) == 1

    error = capsys.readouterr().err
    assert "folders that an earlier split left behind" in error
    assert "Do not commit or share them: they may hold hidden records." in error
    assert "with the markers that the leak audit needs" in error  # removing them loses those
    assert all(name in error for name in leftovers)  # those of both folders, in one message
    assert snapshot(folders) == before


def test_leftovers_are_found_whatever_the_case_of_their_name(folders, capsys) -> None:
    write_earlier_split(folders)
    leftover = ".HIDDEN.split-old-0123456789abcdef"  # left by a split run with .../HIDDEN
    (folders / leftover).mkdir()
    (folders / leftover / "2.json").write_text('{"earlier": "only copy"}')
    before = snapshot(folders)

    assert cli.main(["data", "split", "--force"]) == 1

    assert leftover in capsys.readouterr().err
    assert snapshot(folders) == before


def test_an_output_folder_whose_parent_is_missing_is_created(folders, monkeypatch) -> None:
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(folders / "new" / "public"))

    assert cli.main(["data", "split"]) == 0

    assert entries(folders / "new" / "public") == ["2.json", "3.json"]


def test_folders_next_to_the_output_folders_are_left_alone(folders) -> None:
    neighbours = ["hidden.old", "public.new", "public.old"]
    for name in neighbours:
        (folders / name).mkdir()
        (folders / name / "thesis.txt").write_text("somebody else's work")

    assert cli.main(["data", "split"]) == 0

    for name in neighbours:
        assert (folders / name / "thesis.txt").read_text() == "somebody else's work"
    assert entries(folders) == sorted(["hidden", "public", "raw", *neighbours])


def test_an_invalid_setting_gives_a_message_not_a_traceback(folders, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEVTEAM_TOKEN_CAP_PER_RUN", "0")  # unrelated to data, still invalid

    assert cli.main(["data", "split"]) == 1

    error = capsys.readouterr().err
    assert error.startswith("devteam data split: error: could not read the settings")
    assert "Traceback" not in error
    assert entries(folders) == ["raw"]


def test_raw_files_that_do_not_match_their_checksum_are_refused(folders, capsys) -> None:
    (folders / "raw" / "sanitized.json").write_text("[]")

    assert cli.main(["data", "split"]) == 1

    assert "Run `uv run devteam data fetch` first." in capsys.readouterr().err


# --- Raw files the split refuses, and records it excludes; no message holds task content ---

HIDDEN_TEXT = "made-up hidden text"


def write_sanitized_that_is_not_utf8(path) -> None:
    path.write_bytes(json.dumps([{"task_id": 2, "prompt": HIDDEN_TEXT}]).encode() + b"\xff")


def write_sanitized_with_a_text_task_id(path) -> None:
    row = {"task_id": HIDDEN_TEXT, "prompt": "Add.", "test_list": [], "test_imports": []}
    path.write_text(json.dumps([row]))


def write_plus_with_a_text_task_id(path) -> None:
    row = {"task_id": HIDDEN_TEXT, "code": ADD, "test": SCRIPT}
    pyarrow.parquet.write_table(pyarrow.Table.from_pylist([row]), path)


def write_sanitized_with_task_id(task_id):
    """A writer of a sanitized file whose one row has this task ID."""

    def write(path) -> None:
        row = {"task_id": task_id, "prompt": HIDDEN_TEXT, "test_list": [], "test_imports": []}
        path.write_text(json.dumps([row]))

    return write


def write_sanitized_without_test_list(path) -> None:
    row = {"task_id": 2, "prompt": HIDDEN_TEXT, "test_imports": []}
    path.write_text(json.dumps([row]))


def write_plus_with_a_float_task_id(path) -> None:
    row = {"task_id": 2.0, "code": ADD, "test": HIDDEN_TEXT}
    pyarrow.parquet.write_table(pyarrow.Table.from_pylist([row]), path)


@pytest.mark.parametrize(
    ("read", "write"),
    [
        (split.read_sanitized, write_sanitized_that_is_not_utf8),
        (split.read_sanitized, write_sanitized_with_a_text_task_id),
        (split.read_plus, write_plus_with_a_text_task_id),
        # A task ID is a whole number, not text, a fraction or a boolean that int() accepts.
        (split.read_sanitized, write_sanitized_with_task_id("2")),
        (split.read_sanitized, write_sanitized_with_task_id(2.9)),
        (split.read_sanitized, write_sanitized_with_task_id(True)),
        (split.read_plus, write_plus_with_a_float_task_id),
        (split.read_sanitized, write_sanitized_without_test_list),
    ],
    ids=[
        "sanitized not UTF-8",
        "sanitized task_id",
        "MBPP+ task_id",
        "sanitized task_id '2'",
        "sanitized task_id 2.9",
        "sanitized task_id true",
        "MBPP+ task_id 2.0",
        "sanitized row without a key",
    ],
)
def test_a_raw_file_in_the_wrong_format_is_refused_without_its_content(
    tmp_path, read, write
) -> None:
    path = tmp_path / "raw-file"
    write(path)

    with pytest.raises(split.SplitError) as caught:
        read(path)

    assert "does not have the expected format" in str(caught.value)
    assert HIDDEN_TEXT not in str(caught.value)


def write_sanitized_with_task_2_twice(path) -> None:
    row = {"task_id": 2, "prompt": "Add.", "test_list": [], "test_imports": []}
    path.write_text(json.dumps([row, row | {"prompt": "Add again."}]))


def write_plus_with_task_2_twice(path) -> None:
    row = {"task_id": 2, "code": ADD, "test": SCRIPT}
    pyarrow.parquet.write_table(pyarrow.Table.from_pylist([row, row]), path)


@pytest.mark.parametrize(
    ("read", "write"),
    [
        (split.read_sanitized, write_sanitized_with_task_2_twice),
        (split.read_plus, write_plus_with_task_2_twice),
    ],
    ids=["sanitized", "MBPP+"],
)
def test_a_task_id_that_appears_twice_in_a_raw_file_is_refused(tmp_path, read, write) -> None:
    path = tmp_path / "raw-file"
    write(path)

    with pytest.raises(split.SplitError, match=r"task IDs more than once: \[2\]"):
        read(path)


def test_a_task_with_an_invalid_hidden_record_is_excluded() -> None:
    imports = [42]  # not a line of text, so the hidden record is not valid
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], imports)}

    result = split.split_records(sanitized, [PlusTask(2, ADD, SCRIPT)])

    assert result.public == [] and result.hidden == []
    assert result.excluded == [split.Excluded(2, "the hidden record is not valid")]


@pytest.mark.parametrize("script", ["", "# only a comment\n"])
def test_a_task_whose_test_script_holds_no_code_is_excluded(script) -> None:
    sanitized = {2: SanitizedTask(2, "Add.", ["assert add_numbers(1, 2) == 3"], [])}

    result = split.split_records(sanitized, [PlusTask(2, ADD, script)])

    assert result.public == [] and result.hidden == []
    assert result.excluded == [split.Excluded(2, "the hidden record is not valid")]


# --- Criterion: the split can write public records without signatures ---


def test_the_fallback_writes_public_records_without_signatures(folders) -> None:
    assert cli.main(["data", "split", "--no-signatures"]) == 0

    public_files = json_files(folders / "public")
    hidden_files = json_files(folders / "hidden")
    assert [record["signature"] for record in public_files.values()] == [None, None]
    assert hidden_files["2.json"]["entry_point"] == "add_numbers"
    assert sorted(public_files) == ["2.json", "3.json"]  # the same tasks as with signatures


# --- Criterion: the command never writes to splits/ ---


def splits_fingerprint() -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(split.SPLITS_DIR.iterdir())
    }


def test_splits_folder_is_unchanged_after_a_split(folders) -> None:
    before = splits_fingerprint()

    assert cli.main(["data", "split"]) == 0

    assert splits_fingerprint() == before


@pytest.fixture
def made_up_repo(folders, monkeypatch):
    """A made-up repository, so that a guard that fails cannot write into the real one."""
    repo = folders / "repo"
    for name in ("splits", "data"):
        (repo / name).mkdir(parents=True)
    monkeypatch.setattr(split, "REPO_ROOT", repo)
    monkeypatch.setattr(split, "SPLITS_DIR", repo / "splits")
    return repo


def test_the_guards_use_the_real_repository() -> None:
    assert split.REPO_ROOT == REPO_ROOT
    assert split.SPLITS_DIR == REPO_ROOT / "splits"


@pytest.mark.parametrize("variable", ["DEVTEAM_PUBLIC_DATA_DIR", "DEVTEAM_HIDDEN_DATA_DIR"])
def test_an_output_folder_inside_splits_is_refused(
    folders, made_up_repo, monkeypatch, capsys, variable
) -> None:
    monkeypatch.setenv(variable, str(made_up_repo / "splits" / "records"))
    before = snapshot(folders)

    assert cli.main(["data", "split"]) == 1

    assert "inside splits/" in capsys.readouterr().err
    assert snapshot(folders) == before


def test_an_output_folder_in_the_repository_outside_data_is_refused(
    folders, made_up_repo, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(made_up_repo / "hidden-records"))
    before = snapshot(folders)

    assert cli.main(["data", "split"]) == 1

    assert "not under data/" in capsys.readouterr().err
    assert snapshot(folders) == before


@pytest.mark.parametrize(
    ("folder", "message"),
    [
        ("REPO/SPLITS/records", "inside splits/"),
        ("REPO/hidden-records", "not under data/"),
        ("repo/Data/hidden", "not under data/"),
    ],
    ids=["splits in capitals", "repository in capitals", "Data is not data/"],
)
def test_an_output_folder_in_the_repository_is_found_whatever_its_case(
    folders, made_up_repo, monkeypatch, capsys, folder, message
) -> None:
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(folders / folder))
    before = snapshot(folders)

    assert cli.main(["data", "split"]) == 1

    assert message in capsys.readouterr().err
    assert snapshot(folders) == before


@pytest.mark.parametrize(
    ("variable", "folder"),
    [
        ("DEVTEAM_PUBLIC_DATA_DIR", "raw"),
        ("DEVTEAM_HIDDEN_DATA_DIR", "."),
        ("DEVTEAM_PUBLIC_DATA_DIR", "RAW"),
    ],
    ids=["public is the raw folder", "hidden holds the raw folder", "raw in capitals"],
)
def test_an_output_folder_that_is_or_holds_the_raw_folder_is_refused(
    folders, monkeypatch, capsys, variable, folder
) -> None:
    monkeypatch.setenv(variable, str((folders / folder).resolve()))
    before = snapshot(folders / "raw")

    assert cli.main(["data", "split"]) == 1

    assert "holds the raw data folder" in capsys.readouterr().err
    assert snapshot(folders / "raw") == before
    assert entries(folders) == ["raw"]


def test_the_public_and_the_hidden_folder_must_differ(folders, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(folders / "public"))

    assert cli.main(["data", "split"]) == 1

    assert "separate folders" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("public_folder", "hidden_folder"),
    [("Out", "out"), ("Data", "data/hidden"), ("caf\u00e9", "cafe\u0301")],
    ids=["same folder", "hidden inside public", "Unicode forms"],
)
def test_two_spellings_of_the_same_folder_are_refused(
    folders, monkeypatch, capsys, public_folder, hidden_folder
) -> None:
    monkeypatch.setenv("DEVTEAM_PUBLIC_DATA_DIR", str(folders / public_folder))
    monkeypatch.setenv("DEVTEAM_HIDDEN_DATA_DIR", str(folders / hidden_folder))

    assert cli.main(["data", "split"]) == 1

    assert "separate folders" in capsys.readouterr().err
    assert entries(folders) == ["raw"]
