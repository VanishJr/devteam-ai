"""Split raw data into a public part and a hidden part.

`devteam data split` calls `main`. It reads the two raw files of `devteam data fetch`:

- MBPP+ (`mbppplus.parquet`): the pool of tasks, each with its reference solution and its
  MBPP+ test script;
- MBPP-sanitized (`sanitized-mbpp.json`): the task text, the original asserts and the
  imports they need.

The public folder gets the task text, the function name and the parameter names. The
hidden folder gets the tests and the reference solutions, each record with a unique
random marker line for the leak audit. The signature is read from the `def` line of the
MBPP+ reference solution; annotations and docstrings are dropped.

The command checks its own output and fails if a public record contains an assert,
solution code or a marker. It never writes to splits/.

A split replaces the records of an earlier split, and with them the markers that the leak
audit looks for in the call log (docs/protocol.md, section 9). So while the hidden folder
holds records (`holds_records`), the command refuses to run, before it reads the raw
files, unless it is given `--force`. Audit every sweep run with the earlier records
first. A first split, into folders that are missing or hold no hidden records, needs no
flag.

How a task is split:

1. `find_entry_point`: the one top-level function of the reference solution that the
   original asserts call. A task without exactly one such function is excluded, with the
   reason, and the count of each reason is printed.
2. `signature_of`: its name and parameters, defaults as written in the source.
3. A new marker per hidden record (`new_marker`).
4. `public_record_problems` checks every public record as it will be written. Only if
   there is no problem are both folders replaced, each as a whole, so no record of an
   earlier split stays behind (if there are hidden records, only with `--force`, see
   above). `write_folders` checks both folders and writes both new versions before it
   replaces either; if a replacement fails, the other one is undone. Its docstring says
   what is left, and named, if even that fails.

Requirements (docs/requirements.md): D1, N4.
"""

import ast
import json
import os
import re
import secrets
import shutil
import stat
import sys
import unicodedata
import warnings
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from devteam.benchmark.fetch import (
    MBPP_PLUS,
    MBPP_SANITIZED,
    RawDataSettings,
    RawFile,
    sha256_hex,
)
from devteam.config import REPO_ROOT, Settings
from devteam.domain.models import FunctionSignature, PublicTask
from devteam.scoring.hidden_store import EXCLUDED_FILE, HiddenDataSettings, HiddenRecord

SOURCES = (MBPP_SANITIZED, MBPP_PLUS)  # the raw files this command reads, in this order
SPLITS_DIR = REPO_ROOT / "splits"
MARKER_PREFIX = "devteam-marker-"
# A hidden line this long must not appear in public text (protocol, section 9).
MIN_LEAK_CHARS = 20
PUBLIC_KEYS = {"task_id", "text", "signature"}
# The name of a task record that the split writes, `<task_id>.json`.
TASK_FILE = re.compile(r"[1-9][0-9]*\.json")


class SplitError(Exception):
    """The split cannot be done. The message is written for people and holds no task content."""


class NoSignature(Exception):
    """The function that the tests call cannot be found. The message is the reason."""


@dataclass(frozen=True)
class SanitizedTask:
    """What the split takes from MBPP-sanitized."""

    task_id: int
    text: str
    asserts: list[str]
    test_imports: list[str]


@dataclass(frozen=True)
class PlusTask:
    """What the split takes from MBPP+."""

    task_id: int
    reference: str
    test_script: str


@dataclass(frozen=True)
class Excluded:
    """A pool task that gets no records, and why."""

    task_id: int
    reason: str


@dataclass(frozen=True)
class SplitResult:
    """The records of one split, in task order."""

    public: list[PublicTask]
    hidden: list[HiddenRecord]
    excluded: list[Excluded]


# --- Reading the raw files ---


def task_id_of(row: Mapping[str, object]) -> int:
    """Return the task ID of a raw row. int() would also take "2", 2.9 and True."""
    task_id = row["task_id"]
    if type(task_id) is not int:
        raise TypeError("a task ID is not a whole number")
    return task_id


def read_sanitized(path: Path) -> dict[int, SanitizedTask]:
    """Read MBPP-sanitized (a JSON list) into tasks by task ID."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        tasks = [
            SanitizedTask(
                task_id=task_id_of(row),
                text=row["prompt"],
                asserts=list(row["test_list"]),
                test_imports=list(row["test_imports"]),
            )
            for row in rows
        ]
    except (KeyError, TypeError, ValueError) as error:
        raise format_error(path, error) from None
    refuse_repeated_ids(path, [task.task_id for task in tasks])
    return {task.task_id: task for task in tasks}


def read_plus(path: Path) -> list[PlusTask]:
    """Read MBPP+ (a parquet table) into tasks."""
    import pyarrow.parquet as parquet  # imported here: only this command needs it

    try:
        rows = parquet.read_table(path, columns=["task_id", "code", "test"]).to_pylist()
        tasks = [
            PlusTask(task_id=task_id_of(row), reference=row["code"], test_script=row["test"])
            for row in rows
        ]
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise format_error(path, error) from None
    refuse_repeated_ids(path, [task.task_id for task in tasks])
    return tasks


def format_error(path: Path, error: Exception) -> SplitError:
    """Name the file and the kind of error only: the error's own message can quote the data."""
    return SplitError(f"{path.name} does not have the expected format ({type(error).__name__})")


def refuse_repeated_ids(path: Path, task_ids: Iterable[int]) -> None:
    """Refuse a raw file that has a task more than once; one task is one record per folder."""
    repeated = sorted(task_id for task_id, count in Counter(task_ids).items() if count > 1)
    if repeated:
        raise SplitError(f"{path.name} holds these task IDs more than once: {repeated[:5]}")


# --- Signatures ---


def parse(source: str) -> ast.Module:
    """Parse `source` as `ast.parse` does, without the warnings Python gives for it.

    A backslash escape that Python does not know, in a plain string of the code, makes
    Python warn while parsing. Ignored, the warnings print nothing, and the result does
    not depend on the warning filter: under `python -W error` they would be errors, and
    the task would be excluded.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source)


def called_names(asserts: Iterable[str]) -> set[str]:
    """Return the names of the functions that the asserts call directly, as `name(...)`."""
    names = set()
    for line in asserts:
        try:
            tree = parse(line)
        except SyntaxError:
            raise NoSignature("an original assert does not parse") from None
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                names.add(node.func.id)
    return names


def find_entry_point(reference: str, asserts: Sequence[str]) -> ast.FunctionDef:
    """Return the one top-level function of `reference` that the asserts call."""
    try:
        module = parse(reference)
    except SyntaxError:
        raise NoSignature("the reference solution does not parse") from None
    functions = {node.name: node for node in module.body if isinstance(node, ast.FunctionDef)}
    called = sorted(called_names(asserts) & functions.keys())
    if not called:
        raise NoSignature("the tests call no top-level function of the reference solution")
    if len(called) > 1:
        raise NoSignature("the tests call more than one function of the reference solution")
    return functions[called[0]]


def parameters_of(function: ast.FunctionDef, source: str) -> list[str]:
    """Return the parameters of `function` as in its def line, without annotations.

    Defaults are copied from `source` as written: `["s", "n=2", "*args"]`.
    """
    arguments = function.args

    def written(arg: ast.arg, default: ast.expr | None) -> str:
        if default is None:
            return arg.arg
        return f"{arg.arg}={ast.get_source_segment(source, default)}"

    positional = [*arguments.posonlyargs, *arguments.args]
    defaults = [None] * (len(positional) - len(arguments.defaults)) + [*arguments.defaults]
    items = []
    for index, (arg, default) in enumerate(zip(positional, defaults, strict=True)):
        items.append(written(arg, default))
        if index == len(arguments.posonlyargs) - 1:
            items.append("/")
    if arguments.vararg is not None:
        items.append(f"*{arguments.vararg.arg}")
    elif arguments.kwonlyargs:
        items.append("*")
    for arg, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True):
        items.append(written(arg, default))
    if arguments.kwarg is not None:
        items.append(f"**{arguments.kwarg.arg}")
    return items


def signature_of(function: ast.FunctionDef, source: str) -> FunctionSignature:
    """Return the signature of `function`, checked by `FunctionSignature`."""
    try:
        return FunctionSignature(name=function.name, parameters=parameters_of(function, source))
    except ValidationError:
        raise NoSignature("the signature is not a valid def line") from None


# --- Splitting ---


def new_marker() -> str:
    """Return a new random marker, for example `devteam-marker-3f9c...` (32 hex digits)."""
    return MARKER_PREFIX + secrets.token_hex(16)


def with_marker(marker: str, text: str) -> str:
    """Put the marker in front of `text` as a comment line."""
    return f"# {marker}\n{text}"


def split_records(
    sanitized: Mapping[int, SanitizedTask],
    plus: Sequence[PlusTask],
    with_signatures: bool = True,
    marker: Callable[[], str] = new_marker,
) -> SplitResult:
    """Turn every MBPP+ task into a public and a hidden record, or exclude it with a reason.

    With `with_signatures=False` (the fallback of proposal section 16, decision 2) the
    public records have no signature. The entry point is still found and kept in the
    hidden record, so the same tasks are excluded either way.
    """
    public, hidden, excluded = [], [], []
    for task in sorted(plus, key=lambda task: task.task_id):
        original = sanitized.get(task.task_id)
        if original is None:
            excluded.append(Excluded(task.task_id, "the task is not in MBPP-sanitized"))
            continue
        try:
            function = find_entry_point(task.reference, original.asserts)
            signature = signature_of(function, task.reference)
            public_task = PublicTask(
                task_id=task.task_id,
                text=original.text,
                signature=signature if with_signatures else None,
            )
        except NoSignature as reason:
            excluded.append(Excluded(task.task_id, str(reason)))
            continue
        except ValidationError:
            excluded.append(Excluded(task.task_id, "the public record is not valid"))
            continue
        record_marker = marker()
        try:
            hidden_record = HiddenRecord(
                task_id=task.task_id,
                entry_point=function.name,
                marker=record_marker,
                reference_solution=with_marker(record_marker, task.reference),
                test_imports=original.test_imports,
                asserts=original.asserts,
                plus_test=with_marker(record_marker, task.test_script),
            )
        except ValidationError:  # its message would quote the hidden data
            excluded.append(Excluded(task.task_id, "the hidden record is not valid"))
            continue
        public.append(public_task)
        hidden.append(hidden_record)
    return SplitResult(public=public, hidden=hidden, excluded=excluded)


# --- Checking the public output ---


def signature_lines(module: ast.Module, entry_point: str) -> set[int]:
    """Return the numbers of the lines that hold the def of the top-level `entry_point`.

    They run from the `def` line to the line before the first statement of the body, or
    before that statement's decorators. A one-line `def f(x): return x` gives none: its
    line also holds body code.
    """
    functions = {node.name: node for node in module.body if isinstance(node, ast.FunctionDef)}
    function = functions.get(entry_point)
    if function is None:
        return set()
    first = function.body[0]
    decorators = getattr(first, "decorator_list", [])
    body_start = min([first.lineno, *(decorator.lineno for decorator in decorators)])
    return set(range(function.lineno, body_start))


def docstring_lines(tree: ast.Module) -> set[int]:
    """Return the numbers of the lines that hold a docstring and no statement of the body.

    A docstring is the string that opens a module, class or function; a string at the
    start of an `if` or `for` block is code. A docstring line may share the def line,
    which is public, but if a statement follows on its last line, as in `"Doc."; x = 1`,
    that line counts.
    """
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        first = node.body[0] if node.body else None
        if not (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            continue
        end = first.end_lineno or first.lineno
        if len(node.body) > 1 and node.body[1].lineno == end:  # code follows on its last line
            end -= 1
        lines.update(range(first.lineno, end + 1))
    return lines


def code_lines(source: str, entry_point: str | None = None) -> list[str]:
    """Return the stripped lines of `source` that are code, not comments or docstrings.

    With `entry_point`, the def lines of that function are left out as well: they hold
    the signature, which is public (protocol, section 9). Its body still counts.
    """
    try:
        tree = parse(source)
    except SyntaxError:
        skipped: set[int] = set()
    else:
        skipped = signature_lines(tree, entry_point) if entry_point else set()
        skipped.update(docstring_lines(tree))
    lines = []
    # Split only where Python ends a line, so the numbers match those of `ast`:
    # str.splitlines() also splits at characters such as \x0c or \u2028 inside a string.
    for number, line in enumerate(re.split(r"\r\n|\r|\n", source), start=1):
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and number not in skipped:
            lines.append(stripped)
    return lines


def _strings_in(value: object) -> Iterable[str]:
    """Every string inside a decoded JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings_in(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings_in(item)


def public_record_problems(
    public_files: Mapping[int, str], hidden: Sequence[HiddenRecord]
) -> list[str]:
    """Return what is wrong with the public records as they will be written; empty is good.

    `public_files` maps a task ID to the JSON text of its public record. A record fails if
    it does not have exactly the fields task_id, text and signature; if a line starts with
    `assert`; if it holds a marker; or if it holds a hidden line of MIN_LEAK_CHARS or more:
    a line of an original assert or of the imports the asserts need, or a code line of a
    reference solution (of any task), or a code line of its own task's MBPP+ test script.
    The def lines of a reference's entry point hold the public signature and do not count
    ("other than the signature line", protocol, section 9). The problems name the task
    and the kind of problem, never the content.
    """
    shared_lines = set()
    own_lines: dict[int, set[str]] = {}
    for record in hidden:
        for test in (*record.asserts, *record.test_imports):  # an assert may span lines
            shared_lines.update(code_lines(test))
        shared_lines.update(code_lines(record.reference_solution, record.entry_point))
        own_lines[record.task_id] = set(code_lines(record.plus_test))

    problems = []
    for task_id, text in public_files.items():
        record = json.loads(text)
        if not isinstance(record, dict) or set(record) != PUBLIC_KEYS:
            problems.append(f"task {task_id}: not exactly the fields task_id, text and signature")
            continue
        content = "\n".join(_strings_in(record))
        if any(re.match(r"assert\b", line.strip()) for line in content.splitlines()):
            problems.append(f"task {task_id}: a line that starts with assert")
        if MARKER_PREFIX in content:
            problems.append(f"task {task_id}: a leak marker")
        hidden_lines = shared_lines | own_lines.get(task_id, set())
        if any(len(line) >= MIN_LEAK_CHARS and line in content for line in hidden_lines):
            problems.append(f"task {task_id}: a line of a hidden test or reference solution")
    return problems


# --- Writing ---


def caseless(text: str) -> str:
    """Return `text` so that spellings that differ only in case or Unicode form are equal."""
    # The canonical caseless match of the Unicode standard: NFD(casefold(NFD(text))).
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())


def path_key(path: Path) -> Path:
    """Return `path`, resolved, in a form in which two spellings of one folder are equal.

    macOS and Windows ignore case in names: "Out" and "out" are one folder. macOS also
    ignores the Unicode form of a name: an accented letter written as one character or as
    a letter and an accent. On Linux such names are different folders, so the checks that
    use this key refuse more than they must there, never less. Aliases that `resolve` does
    not see, such as the /System/Volumes/Data prefix of macOS, are not recognized.
    """
    return Path(caseless(str(path.resolve())))


def check_output_folder(folder: Path, raw_dir: Path) -> None:
    """Refuse an output folder in splits/, outside data/ in the repo, or around raw data.

    Folders are compared with `path_key`, so another spelling of a folder does not get
    past a check. Only "under data/" is compared exactly: on Linux, Data/ is another
    folder, which git does not ignore.
    """
    key = path_key(folder)
    if key.is_relative_to(path_key(SPLITS_DIR)):
        raise SplitError(f"{folder} is inside splits/, which this command never writes to")
    under_data = folder.resolve().is_relative_to(REPO_ROOT.resolve() / "data")
    if key.is_relative_to(path_key(REPO_ROOT)) and not under_data:
        raise SplitError(
            f"{folder} is inside the repository but not under data/, so git could commit it. "
            "Set DEVTEAM_PUBLIC_DATA_DIR and DEVTEAM_HIDDEN_DATA_DIR to folders under data/."
        )
    if path_key(raw_dir).is_relative_to(key):
        raise SplitError(f"{folder} holds the raw data folder; choose another output folder")


def leftovers_of(folder: Path) -> list[Path]:
    """Return the `.<name>.split-*` folders that an earlier split left next to `folder`."""
    if not folder.parent.is_dir():
        return []
    prefix = caseless(f".{folder.name}.split-")  # as `path_key`: another spelling still counts
    return sorted(
        path for path in folder.parent.iterdir() if caseless(path.name).startswith(prefix)
    )


def holds_records(folder: Path) -> bool:
    """Return whether `folder` holds a record file of the kind the split writes there.

    That is a file named `<task_id>.json` or `excluded.json`. As in `check_split_folder`,
    a folder or a symbolic link with such a name is not one: `check_split_folder` refuses
    it later. A missing folder holds none.
    """
    if not folder.is_dir():
        return False
    return any(
        path.is_file()
        and not path.is_symlink()
        and (TASK_FILE.fullmatch(path.name) or path.name == EXCLUDED_FILE)
        for path in folder.iterdir()
    )


def check_split_folder(folder: Path, files: Mapping[str, str]) -> None:
    """Refuse a folder that the split must not replace with `files`.

    The split replaces its folders as a whole, so it refuses a folder it cannot write to
    and a folder that holds anything but task records (`<task_id>.json`) and the other
    files it writes there (`excluded.json` in the hidden folder). A symbolic link is not a
    file the split wrote.
    """
    if not folder.exists():
        return
    if not os.access(folder, os.W_OK):
        raise SplitError(f"{folder} cannot be written to, so the split does not replace it")
    foreign = sorted(
        path.name
        for path in folder.iterdir()
        if path.is_symlink()
        or not path.is_file()
        or not (TASK_FILE.fullmatch(path.name) or path.name in files)
    )
    if foreign:
        raise SplitError(f"{folder} holds files that the split did not write: {foreign[:3]}")


def write_folders(contents: Mapping[Path, Mapping[str, str]]) -> list[Path]:
    """Make each folder hold exactly its files (name to text), replacing what was there.

    A folder given as a symbolic link is replaced where the link points; the link stays.

    1. The split refuses to run while folders that an earlier split left behind lie next
       to a folder (`leftovers_of`): they may hold the only copy of earlier records.
       Every folder is checked (`check_split_folder`).
    2. Each new version is written into a folder next to its folder,
       `.<name>.split-new-<random>`. While it is written only its owner may read it, if it
       replaces a folder; then it gets that folder's permissions. Nothing is replaced yet.
    3. One folder after the other: the folder is renamed to `.<name>.split-old-<random>`
       and its new version takes its name. Both renames stay inside one parent folder.
    4. The old versions are removed.

    If steps 2 or 3 fail, or are interrupted, the folders already replaced are swapped
    back, so either every folder is replaced or none is. `.split-` folders stay behind if
    swapping back fails as well, or if a new or an old version cannot be removed; step 1
    of the next split names them.

    Returns the old versions that step 4 could not remove. The split itself is complete;
    the caller tells the user to remove them.
    """
    contents = {folder.resolve(): files for folder, files in contents.items()}
    leftovers = [path for folder in contents for path in leftovers_of(folder)]
    if leftovers:
        raise SplitError(
            f"folders that an earlier split left behind: {[str(p) for p in leftovers]}. "
            "They may hold the only copy of earlier records, with the markers that the leak "
            "audit needs: check them, keep what you need, remove them, and run the split again. "
            "Do not commit or share them: they may hold hidden records."
        )
    for folder, files in contents.items():
        check_split_folder(folder, files)
    new_and_old: dict[Path, tuple[Path, Path]] = {}
    swapping: list[Path] = []
    try:
        for folder, files in contents.items():
            folder.parent.mkdir(parents=True, exist_ok=True)
            random = secrets.token_hex(8)
            new = folder.with_name(f".{folder.name}.split-new-{random}")
            old = folder.with_name(f".{folder.name}.split-old-{random}")
            new_and_old[folder] = (new, old)
            new.mkdir(mode=0o700 if folder.exists() else 0o777)  # 0o777 is cut by the umask
            for name, text in files.items():
                (new / name).write_text(text, encoding="utf-8")
            if folder.exists():
                new.chmod(stat.S_IMODE(folder.stat().st_mode))
        for folder, (new, old) in new_and_old.items():
            swapping.append(folder)  # before the renames, so an interrupt is undone too
            if folder.exists():
                folder.rename(old)
            new.rename(folder)
    except BaseException:
        for folder in reversed(swapping):
            new = new_and_old[folder][0]
            if not new.exists():  # the new version took the folder's place: move it out again
                folder.rename(new)
        raise
    finally:
        for folder, (_, old) in new_and_old.items():
            if old.exists() and not folder.exists():
                old.rename(folder)  # put the old version back
        for new, _ in new_and_old.values():
            shutil.rmtree(new, ignore_errors=True)  # what stays is named by the next split
    not_removed = []
    for _, old in new_and_old.values():
        shutil.rmtree(old, ignore_errors=True)
        if old.exists():
            not_removed.append(old)
    return not_removed


def read_raw_file(raw_dir: Path, file: RawFile) -> Path:
    """Return the path of a raw file after checking it against its pinned checksum."""
    path = raw_dir / file.name
    if not path.is_file() or sha256_hex(path.read_bytes()) != file.sha256:
        raise SplitError(
            f"{path} is missing or does not match its pinned checksum. "
            "Run `uv run devteam data fetch` first."
        )
    return path


def main(with_signatures: bool = True, force: bool = False) -> int:
    """Run `devteam data split`: print a summary and return the exit code.

    With `force=True` the split replaces the hidden records of an earlier split.
    """
    try:
        raw_dir = RawDataSettings().raw_data_dir
        public_dir = Settings().public_data_dir
        hidden_dir = HiddenDataSettings().hidden_data_dir
    # As in `devteam data fetch`: ValidationError (an invalid value) is a ValueError, as is a
    # .env that is not UTF-8; OSError: a .env that cannot be read. Settings hold no task data.
    except (ValueError, OSError) as error:
        print(
            f"devteam data split: error: could not read the settings from .env or the "
            f"environment: {error}",
            file=sys.stderr,
        )
        return 1
    try:
        for folder in (public_dir, hidden_dir):
            check_output_folder(folder, raw_dir)
        public, hidden = (path_key(path) for path in (public_dir, hidden_dir))
        if public.is_relative_to(hidden) or hidden.is_relative_to(public):
            raise SplitError("the public and the hidden folder must be separate folders")
        if not force and holds_records(hidden_dir):
            raise SplitError(
                f"{hidden_dir} holds the hidden records of an earlier split. A new split gives "
                "every record a new marker, so the leak audit of a sweep run with the earlier "
                "records could no longer find their markers (docs/protocol.md, section 9). "
                "Audit every such sweep first, then run the same command again with `--force` "
                "to replace both folders."
            )
        sanitized_file, plus_file = SOURCES
        sanitized = read_sanitized(read_raw_file(raw_dir, sanitized_file))
        plus = read_plus(read_raw_file(raw_dir, plus_file))
        result = split_records(sanitized, plus, with_signatures)

        public_files = {
            task.task_id: task.model_dump_json(indent=2) + "\n" for task in result.public
        }
        problems = public_record_problems(public_files, result.hidden)
        if problems:
            listed = "\n  ".join(problems[:20])
            raise SplitError(
                f"the self-check found {len(problems)} problem(s) in the public records, so "
                f"nothing was written:\n  {listed}\nTell the data lead; do not edit the output."
            )
        hidden_files = {
            f"{record.task_id}.json": record.model_dump_json(indent=2) + "\n"
            for record in result.hidden
        }
        excluded = [{"task_id": item.task_id, "reason": item.reason} for item in result.excluded]
        hidden_files[EXCLUDED_FILE] = json.dumps(excluded, indent=2) + "\n"
        not_removed = write_folders(
            {
                public_dir: {f"{task_id}.json": text for task_id, text in public_files.items()},
                hidden_dir: hidden_files,
            }
        )
    except (SplitError, OSError) as error:
        print(f"devteam data split: error: {error}", file=sys.stderr)
        return 1

    for old in not_removed:
        print(
            f"devteam data split: warning: the split is complete, but the earlier records in "
            f"{old} could not be removed. Remove that folder by hand, and do not commit or "
            "share it: it may hold hidden records. The next split refuses to run while it "
            "is there.",
            file=sys.stderr,
        )
    print(f"Read {len(plus)} MBPP+ tasks and {len(sanitized)} MBPP-sanitized tasks.")
    print(f"Wrote {len(result.public)} public records to {public_dir}")
    print(f"  and {len(result.hidden)} hidden records to {hidden_dir}")
    print("  " + ("with signatures." if with_signatures else "without signatures (fallback)."))
    print(f"Excluded {len(result.excluded)} task(s), listed in {hidden_dir / EXCLUDED_FILE}:")
    for reason, count in sorted(Counter(item.reason for item in result.excluded).items()):
        print(f"  {count:4d}  {reason}")
    return 0
