"""Gaps that the hidden-data import contracts do not see (issue #60).

`uv run lint-imports` checks the contracts in `pyproject.toml` (AGENTS.md rule 1), but these
things stay out of its sight:

- the `__init__.py` of a package that holds run-time code but is not run-time code itself.
  Importing `devteam.benchmark.public` runs `devteam/benchmark/__init__.py` first, and
  import-linter does not follow that step;
- the two hidden-data contracts drifting apart: each keeps its own copy of the run-time list;
- an option in a contract, such as `ignore_imports`, that lets an import through;
- a new module that no contract names and no listed module imports;
- a Python file in a folder without `__init__.py`: import-linter skips that folder, but
  Python still imports the file;
- what the subcommands `run`, `serve` and `eval` import: `devteam.cli` is in no contract.
  Each must import its logic from run-time modules only, so the contracts check that logic.

The tests here close these gaps. Every module under `src/devteam` belongs to exactly one
group:

- run-time side: the source modules of the two contracts, and every module inside them;
- data or scoring side: `DATA_AND_SCORING_SIDE` below, the modules the contracts forbid;
- CLI: `devteam.cli`, whose subcommands import inside their own bodies (implementation plan,
  section 4.7), and `devteam.demo`, which starts subcommands as processes and may not import
  any devteam module;
- parent package: `PARENT_PACKAGES` below, a package with modules of both sides inside. Its
  `__init__.py` may not import any devteam module.

A new module makes `test_every_module_belongs_to_exactly_one_group` fail until it is added to
one group: run-time modules to both contracts in `pyproject.toml`, all others to a list here.

The tests read source files with `ast` and `pyproject.toml` with `tomllib`. They import
nothing from devteam, and the code samples below are parsed, never run.

Not covered: a dynamic import under another name, for example an alias of `import_module`
or `runpy`. Reading the source cannot find every such call. The guard for that is the check
at the start of every run that no scoring module is loaded, which backlog B-10 adds.
"""

import ast
import tomllib
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[2]
PYPROJECT = REPOSITORY / "pyproject.toml"
SOURCE_ROOT = REPOSITORY / "src" / "devteam"

# Found by name: a renamed or removed contract fails the tests below.
HIDDEN_DATA_CONTRACTS = (
    "Run-time code never imports hidden-test code",
    "Run-time code never reads scores",
)
# Any other key is an option that could let an import through, such as `ignore_imports`,
# `allow_indirect_imports` or `as_packages = false`.
CONTRACT_KEYS = {"name", "type", "source_modules", "forbidden_modules"}

# The data pipeline that handles hidden tests, the scoring package and the score readers.
# Run-time code may not import them; this list must equal the contracts' forbidden modules.
DATA_AND_SCORING_SIDE = (
    "devteam.benchmark.fetch",
    "devteam.benchmark.split",
    "devteam.benchmark.freeze",
    "devteam.scoring",
    "devteam.evaluation.metrics",
    "devteam.evaluation.report",
)

CLI = ("devteam.cli", "devteam.demo")
CLI_FILE = SOURCE_ROOT / "cli.py"
# The subcommands that start runs. Each imports its logic from run-time modules only, so the
# contracts check everything it loads (issue #60, item 2).
RUN_TIME_COMMANDS = ("cmd_run", "cmd_serve", "cmd_eval")

# Packages that are not run-time code but have run-time modules inside.
PARENT_PACKAGES = ("devteam", "devteam.benchmark", "devteam.evaluation")

HOW_TO_CLASSIFY = "see the docstring of tests/unit/test_import_contracts.py"


def is_inside(module: str, package: str) -> bool:
    """Say whether `module` is `package` itself or a module inside it."""
    return module == package or module.startswith(package + ".")


def may_import_devteam(node: ast.AST) -> bool:
    """Say whether one syntax node may import a devteam module.

    True for `import devteam...`, `from devteam... import`, a relative import such as
    `from . import split`, and any call of `__import__` or `import_module`, whatever it loads.
    """
    if isinstance(node, ast.Import):
        return any(is_inside(alias.name, "devteam") for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        return node.level > 0 or is_inside(node.module or "", "devteam")
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name):
            return node.func.id in ("__import__", "import_module")
        if isinstance(node.func, ast.Attribute):
            return node.func.attr in ("__import__", "import_module")
    return False


def devteam_imports(source: str) -> list[str]:
    """Return every statement in `source` that may import a devteam module, with its line.

    The whole file is searched, also inside a function or an `if`.
    """
    return [
        f"line {node.lineno}: {ast.unparse(node)}"
        for node in ast.walk(ast.parse(source))
        if may_import_devteam(node)
    ]


def module_names(source_root: Path) -> list[str]:
    """Return the dotted name of every Python module under `source_root`, sorted.

    `source_root` is the package folder, for example `src/devteam`. A package is named after
    its folder, so `devteam/benchmark/__init__.py` gives `devteam.benchmark`.
    """
    names = []
    for path in source_root.rglob("*.py"):
        parts = path.relative_to(source_root.parent).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        names.append(".".join(parts))
    return sorted(names)


def files_outside_packages(source_root: Path) -> list[str]:
    """Return every Python file under `source_root` with a folder above it that has no
    `__init__.py`, naming the file and those folders."""
    problems = []
    for path in sorted(source_root.rglob("*.py")):
        folders = [folder for folder in path.parents if folder.is_relative_to(source_root)]
        missing = [folder for folder in folders if not (folder / "__init__.py").exists()]
        if missing:
            names = ", ".join(str(folder.relative_to(source_root.parent)) for folder in missing)
            problems.append(f"{path.relative_to(source_root.parent)}: no __init__.py in {names}")
    return problems


def read_contracts(pyproject: Path) -> dict[str, dict]:
    """Return the import-linter contracts in `pyproject` by name."""
    settings = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return {
        contract["name"]: contract for contract in settings["tool"]["importlinter"]["contracts"]
    }


def contract_problems(
    contracts: dict[str, dict], data_and_scoring_side: tuple[str, ...]
) -> list[str]:
    """Return what is wrong with the two hidden-data contracts; empty means all is well.

    Both contracts must exist, be `forbidden` contracts without further options, list the
    same run-time modules, and together forbid exactly the modules of `data_and_scoring_side`.
    """
    missing = [name for name in HIDDEN_DATA_CONTRACTS if name not in contracts]
    if missing:
        return [f"pyproject.toml has no contract named {name!r}" for name in missing]

    first, second = (contracts[name] for name in HIDDEN_DATA_CONTRACTS)
    problems = []
    for contract in (first, second):
        if contract.get("type") != "forbidden":
            problems.append(f"{contract['name']!r} is not a forbidden contract")
        options = sorted(set(contract) - CONTRACT_KEYS)
        if options:
            problems.append(f"{contract['name']!r} has options this test does not allow: {options}")
    if set(first["source_modules"]) != set(second["source_modules"]):
        only_first = sorted(set(first["source_modules"]) - set(second["source_modules"]))
        only_second = sorted(set(second["source_modules"]) - set(first["source_modules"]))
        problems.append(
            "the two contracts list different run-time modules: "
            f"only in {first['name']!r}: {only_first}, only in {second['name']!r}: {only_second}"
        )
    forbidden = set(first["forbidden_modules"]) | set(second["forbidden_modules"])
    if forbidden != set(data_and_scoring_side):
        problems.append(
            "the contracts forbid other modules than DATA_AND_SCORING_SIDE: "
            f"only forbidden: {sorted(forbidden - set(data_and_scoring_side))}, "
            f"only in the list: {sorted(set(data_and_scoring_side) - forbidden)}"
        )
    return problems


def classification_problems(
    modules: list[str],
    run_time: list[str],
    data_and_scoring_side: tuple[str, ...],
    cli: tuple[str, ...],
    parent_packages: tuple[str, ...],
) -> list[str]:
    """Return every module in no group or in more than one, and every listed name that is
    not a module; empty means all is well."""
    problems = []
    for module in modules:
        groups = []
        if any(is_inside(module, name) for name in run_time):
            groups.append("the run-time side")
        if any(is_inside(module, name) for name in data_and_scoring_side):
            groups.append("the data or scoring side")
        if any(is_inside(module, name) for name in cli):
            groups.append("the CLI")
        if module in parent_packages:
            groups.append("the parent packages")
        if not groups:
            problems.append(f"{module} belongs to no group ({HOW_TO_CLASSIFY})")
        elif len(groups) > 1:
            problems.append(f"{module} belongs to {' and '.join(groups)}")

    for name in [*run_time, *data_and_scoring_side, *cli, *parent_packages]:
        if name not in modules:
            problems.append(f"{name} is listed, but there is no such module")
    return problems


def command_import_problems(
    source: str, commands: tuple[str, ...], run_time: list[str]
) -> list[str]:
    """Return every devteam import in the functions `commands` of `source` that is not from
    a run-time module, and every function that is missing; empty means all is well.

    A relative or dynamic import cannot be checked here, so it counts as a problem too.
    """
    functions = {
        node.name: node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.FunctionDef)
    }
    problems = []
    for command in commands:
        if command not in functions:
            problems.append(f"there is no function {command}")
            continue
        for node in ast.walk(functions[command]):
            if not may_import_devteam(node):
                continue
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                imported = [node.module]
            else:
                imported = [ast.unparse(node)]
            problems.extend(
                f"{command}, line {node.lineno}: {name} is not a run-time module"
                for name in imported
                if not any(is_inside(name, module) for module in run_time)
            )
    return problems


# The checks on this repository.


@pytest.mark.parametrize("package", PARENT_PACKAGES)
def test_a_parent_package_init_imports_no_devteam_module(package: str) -> None:
    init_file = SOURCE_ROOT.parent / package.replace(".", "/") / "__init__.py"

    assert devteam_imports(init_file.read_text(encoding="utf-8")) == []


def test_both_hidden_data_contracts_list_the_same_modules() -> None:
    assert contract_problems(read_contracts(PYPROJECT), DATA_AND_SCORING_SIDE) == []


def test_every_module_belongs_to_exactly_one_group() -> None:
    run_time = read_contracts(PYPROJECT)[HIDDEN_DATA_CONTRACTS[0]]["source_modules"]

    problems = classification_problems(
        module_names(SOURCE_ROOT), run_time, DATA_AND_SCORING_SIDE, CLI, PARENT_PACKAGES
    )

    assert problems == []


def test_every_python_file_is_inside_a_package() -> None:
    assert files_outside_packages(SOURCE_ROOT) == []


def test_the_demo_command_imports_no_devteam_module() -> None:
    source = (SOURCE_ROOT / "demo.py").read_text(encoding="utf-8")

    assert devteam_imports(source) == []


def test_run_serve_and_eval_import_only_run_time_modules() -> None:
    run_time = read_contracts(PYPROJECT)[HIDDEN_DATA_CONTRACTS[0]]["source_modules"]
    source = CLI_FILE.read_text(encoding="utf-8")

    assert command_import_problems(source, RUN_TIME_COMMANDS, run_time) == []


# The checks themselves, on made-up input: a broken check must not pass in silence.


@pytest.mark.parametrize(
    "source",
    [
        "import devteam",
        "import devteam.scoring",
        "import os, devteam.benchmark.split as split",
        "from devteam import scoring",
        "from devteam.evaluation.metrics import pass_rate",
        "from . import split",
        "from .metrics import pass_rate",
        "from .. import scoring",
        "def load():\n    from devteam.scoring import scorer\n",
        "if TYPE_CHECKING:\n    from devteam import scoring\n",
        "import importlib\nimportlib.import_module('devteam.scoring')\n",
        "__import__('devteam.scoring')",
    ],
)
def test_an_import_of_a_devteam_module_is_found(source: str) -> None:
    assert len(devteam_imports(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        '"""Only `devteam.benchmark.public` may be imported by run-time code."""',
        '__version__ = "0.0.0"',
        "import os",
        "from importlib import metadata",
        "import devteamx",
    ],
)
def test_a_file_without_devteam_imports_passes(source: str) -> None:
    assert devteam_imports(source) == []


FAKE_TREE = [
    "__init__.py",
    "cli.py",
    "benchmark/__init__.py",
    "benchmark/public.py",
    "web/__init__.py",
    "web/routes/__init__.py",
    "agents/__init__.py",
    "agents/prompts/README.md",
]


def write_tree(root: Path, relative_paths: list[str]) -> None:
    """Create empty files at the given paths below `root`."""
    for relative in relative_paths:
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text("")


def test_module_names_cover_packages_and_modules(tmp_path: Path) -> None:
    write_tree(tmp_path / "devteam", FAKE_TREE)

    assert module_names(tmp_path / "devteam") == [
        "devteam",
        "devteam.agents",
        "devteam.benchmark",
        "devteam.benchmark.public",
        "devteam.cli",
        "devteam.web",
        "devteam.web.routes",
    ]


def test_a_tree_of_packages_passes(tmp_path: Path) -> None:
    write_tree(tmp_path / "devteam", FAKE_TREE)

    assert files_outside_packages(tmp_path / "devteam") == []


def test_a_python_file_in_a_folder_without_init_is_reported(tmp_path: Path) -> None:
    write_tree(tmp_path / "devteam", [*FAKE_TREE, "agents/tools/helper.py"])

    assert files_outside_packages(tmp_path / "devteam") == [
        "devteam/agents/tools/helper.py: no __init__.py in devteam/agents/tools"
    ]


def contracts_with(first_sources: list[str], second_sources: list[str]) -> dict[str, dict]:
    """Build the two hidden-data contracts with the given run-time lists."""
    return {
        HIDDEN_DATA_CONTRACTS[0]: {
            "name": HIDDEN_DATA_CONTRACTS[0],
            "type": "forbidden",
            "source_modules": first_sources,
            "forbidden_modules": ["devteam.scoring"],
        },
        HIDDEN_DATA_CONTRACTS[1]: {
            "name": HIDDEN_DATA_CONTRACTS[1],
            "type": "forbidden",
            "source_modules": second_sources,
            "forbidden_modules": ["devteam.evaluation.report"],
        },
    }


FAKE_SCORING_SIDE = ("devteam.scoring", "devteam.evaluation.report")


def test_two_contracts_with_the_same_modules_pass() -> None:
    contracts = contracts_with(["devteam.agents", "devteam.web"], ["devteam.web", "devteam.agents"])

    assert contract_problems(contracts, FAKE_SCORING_SIDE) == []


def test_a_module_missing_from_one_contract_is_reported() -> None:
    contracts = contracts_with(["devteam.agents", "devteam.web"], ["devteam.agents"])

    [problem] = contract_problems(contracts, FAKE_SCORING_SIDE)
    assert "different run-time modules" in problem
    assert "['devteam.web']" in problem


def test_a_renamed_contract_is_reported() -> None:
    contracts = contracts_with(["devteam.agents"], ["devteam.agents"])
    contracts["Agents never read scores"] = contracts.pop(HIDDEN_DATA_CONTRACTS[1])

    assert contract_problems(contracts, FAKE_SCORING_SIDE) == [
        f"pyproject.toml has no contract named {HIDDEN_DATA_CONTRACTS[1]!r}"
    ]


@pytest.mark.parametrize(
    "scoring_side",
    [
        ("devteam.scoring",),  # a forbidden module was dropped from the list
        (*FAKE_SCORING_SIDE, "devteam.benchmark.split"),  # a listed module is not forbidden
    ],
)
def test_forbidden_modules_that_differ_from_the_list_are_reported(scoring_side) -> None:
    contracts = contracts_with(["devteam.agents"], ["devteam.agents"])

    [problem] = contract_problems(contracts, scoring_side)
    assert "forbid other modules than DATA_AND_SCORING_SIDE" in problem


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("ignore_imports", ["devteam.agents.coder -> devteam.scoring.scorer"]),
        ("allow_indirect_imports", True),
        ("as_packages", False),
    ],
)
def test_an_option_that_could_let_an_import_through_is_reported(option, value) -> None:
    contracts = contracts_with(["devteam.agents"], ["devteam.agents"])
    contracts[HIDDEN_DATA_CONTRACTS[0]][option] = value

    assert contract_problems(contracts, FAKE_SCORING_SIDE) == [
        f"{HIDDEN_DATA_CONTRACTS[0]!r} has options this test does not allow: [{option!r}]"
    ]


def test_a_contract_of_another_type_is_reported() -> None:
    contracts = contracts_with(["devteam.agents"], ["devteam.agents"])
    contracts[HIDDEN_DATA_CONTRACTS[1]]["type"] = "independence"

    assert contract_problems(contracts, FAKE_SCORING_SIDE) == [
        f"{HIDDEN_DATA_CONTRACTS[1]!r} is not a forbidden contract"
    ]


FAKE_MODULES = [
    "devteam",
    "devteam.agents",
    "devteam.agents.coder",
    "devteam.benchmark",
    "devteam.benchmark.public",
    "devteam.benchmark.split",
    "devteam.cli",
    "devteam.scoring",
    "devteam.scoring.scorer",
]
FAKE_RUN_TIME = ["devteam.agents", "devteam.benchmark.public"]
FAKE_DATA_AND_SCORING = ("devteam.benchmark.split", "devteam.scoring")
FAKE_CLI = ("devteam.cli",)
FAKE_PARENTS = ("devteam", "devteam.benchmark")


def test_modules_that_each_belong_to_one_group_pass() -> None:
    problems = classification_problems(
        FAKE_MODULES, FAKE_RUN_TIME, FAKE_DATA_AND_SCORING, FAKE_CLI, FAKE_PARENTS
    )

    assert problems == []


@pytest.mark.parametrize(
    "new_module",
    ["devteam.plots", "devteam.benchmark.cache", "devteam.analysis", "devteam.analysis.plots"],
)
def test_a_module_in_no_group_is_reported(new_module: str) -> None:
    problems = classification_problems(
        [*FAKE_MODULES, new_module], FAKE_RUN_TIME, FAKE_DATA_AND_SCORING, FAKE_CLI, FAKE_PARENTS
    )

    assert problems == [f"{new_module} belongs to no group ({HOW_TO_CLASSIFY})"]


def test_a_module_in_two_groups_is_reported() -> None:
    run_time = [*FAKE_RUN_TIME, "devteam.benchmark.split"]

    problems = classification_problems(
        FAKE_MODULES, run_time, FAKE_DATA_AND_SCORING, FAKE_CLI, FAKE_PARENTS
    )

    assert problems == [
        "devteam.benchmark.split belongs to the run-time side and the data or scoring side"
    ]


def test_a_listed_name_that_is_not_a_module_is_reported() -> None:
    run_time = [*FAKE_RUN_TIME, "devteam.gone"]

    problems = classification_problems(
        FAKE_MODULES, run_time, FAKE_DATA_AND_SCORING, FAKE_CLI, FAKE_PARENTS
    )

    assert problems == ["devteam.gone is listed, but there is no such module"]


FAKE_COMMAND_RUN_TIME = ["devteam.orchestrator", "devteam.web"]


def test_a_command_that_imports_run_time_logic_passes() -> None:
    source = (
        "def cmd_run(args):\n"
        "    from devteam.orchestrator.launch import run_command\n"
        "    return run_command(args.task, args.variant)\n"
        "def cmd_serve(args):\n"
        "    return 1\n"
    )

    assert command_import_problems(source, ("cmd_run", "cmd_serve"), FAKE_COMMAND_RUN_TIME) == []


@pytest.mark.parametrize(
    ("body", "found"),
    [
        ("from devteam.scoring import scorer", "devteam.scoring"),
        ("import devteam.evaluation.metrics", "devteam.evaluation.metrics"),
        ("from devteam import orchestrator", "devteam"),
        ("from . import launch", "from . import launch"),
        ("__import__('devteam.web')", "__import__('devteam.web')"),
    ],
)
def test_a_command_that_imports_anything_else_is_reported(body: str, found: str) -> None:
    source = f"def cmd_run(args):\n    {body}\n    return 0\n"

    assert command_import_problems(source, ("cmd_run",), FAKE_COMMAND_RUN_TIME) == [
        f"cmd_run, line 2: {found} is not a run-time module"
    ]


def test_a_missing_command_is_reported() -> None:
    assert command_import_problems("", ("cmd_eval",), FAKE_COMMAND_RUN_TIME) == [
        "there is no function cmd_eval"
    ]
