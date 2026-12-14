"""Tests of the check that no scoring module is loaded when a run starts (backlog B-10)."""

import json
import subprocess
import sys
import tomllib
import types
from pathlib import Path

import pytest

from devteam.orchestrator.scoring_guard import (
    SCORING_MODULES,
    ScoringModuleLoadedError,
    check_no_scoring_module_loaded,
    scoring_modules_in,
)

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
HIDDEN_DATA_CONTRACTS = (
    "Run-time code never imports hidden-test code",
    "Run-time code never reads scores",
)

# Run in a fresh interpreter: import every module named in argv[1], and every module inside
# a package among them, then run the check and print what was imported and loaded.
IMPORT_EVERY_RUN_TIME_MODULE = """
import importlib, json, pkgutil, sys
imported = []
for name in json.loads(sys.argv[1]):
    module = importlib.import_module(name)
    imported.append(name)
    if hasattr(module, "__path__"):
        for info in pkgutil.walk_packages(module.__path__, name + "."):
            importlib.import_module(info.name)
            imported.append(info.name)
from devteam.orchestrator.scoring_guard import check_no_scoring_module_loaded
check_no_scoring_module_loaded()
loaded = sorted(name for name in sys.modules if name.startswith("devteam"))
print(json.dumps({"imported": imported, "loaded": loaded}))
"""


def hidden_data_contracts() -> list[dict]:
    """Return the two hidden-data contracts of `pyproject.toml`."""
    config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    contracts = config["tool"]["importlinter"]["contracts"]
    found = [contract for contract in contracts if contract["name"] in HIDDEN_DATA_CONTRACTS]
    assert len(found) == len(HIDDEN_DATA_CONTRACTS)
    return found


def test_the_scoring_modules_are_the_modules_the_import_contracts_forbid() -> None:
    forbidden = {
        name for contract in hidden_data_contracts() for name in contract["forbidden_modules"]
    }

    assert len(set(SCORING_MODULES)) == len(SCORING_MODULES)
    assert set(SCORING_MODULES) == forbidden


@pytest.mark.parametrize(
    "name",
    [
        "devteam.scoring",
        "devteam.scoring.scorer",
        "devteam.benchmark.fetch",
        "devteam.benchmark.split",
        "devteam.benchmark.freeze",
        "devteam.evaluation.metrics",
        "devteam.evaluation.report",
    ],
)
def test_a_scoring_module_or_a_module_inside_one_is_found(name: str) -> None:
    assert scoring_modules_in([name]) == [name]


@pytest.mark.parametrize(
    "name",
    [
        "devteam",
        "devteam.benchmark",
        "devteam.benchmark.public",
        "devteam.evaluation",
        "devteam.evaluation.runner",
        "devteam.scoringx",
        "devteam.orchestrator.scoring_guard",
    ],
)
def test_a_run_time_or_parent_module_is_not_a_scoring_module(name: str) -> None:
    assert scoring_modules_in([name]) == []


def test_the_check_names_every_loaded_scoring_module(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in scoring_modules_in(list(sys.modules)):  # loaded by another test, if any
        monkeypatch.delitem(sys.modules, name)
    check_no_scoring_module_loaded()  # nothing loaded: passes

    for name in ("devteam.scoring.scorer", "devteam.evaluation.report"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))

    with pytest.raises(ScoringModuleLoadedError, match=r"report, devteam\.scoring\.scorer\."):
        check_no_scoring_module_loaded()


def test_importing_every_run_time_module_in_a_fresh_interpreter_loads_no_scoring_module() -> None:
    # A fresh interpreter, because this test process may have imported other modules.
    first, second = (contract["source_modules"] for contract in hidden_data_contracts())
    assert first == second
    script = IMPORT_EVERY_RUN_TIME_MODULE

    result = subprocess.run(  # noqa: S603 - our own code, not model-written code
        [sys.executable, "-c", script, json.dumps(first)], capture_output=True, text=True
    )

    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    for module in ("devteam.orchestrator.engine", "devteam.llm.gateway", "devteam.web.app"):
        assert module in output["imported"]
    assert scoring_modules_in(output["loaded"]) == []
