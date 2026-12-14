"""The check at the start of every run that no scoring module is loaded in its process.

Run-time code never imports hidden-test code and never reads scores (AGENTS.md rule 1).
`uv run lint-imports` checks the imports written in the source. This module checks the
process itself, at the start of every run, so that it also finds a module that came in
another way: a dynamic import, or a process that scored something before it started a run.

A scoring module is a module that the two hidden-data import contracts in `pyproject.toml`
forbid, or a module inside one of them: the data pipeline that handles hidden tests, the
scoring package and the score readers. `SCORING_MODULES` is that list, and a unit test
keeps it equal to the contracts.

If one is loaded, the run does not start: `ScoringModuleLoadedError` names the modules, and
the engine has not created an ID or written anything yet.

Requirements (docs/requirements.md): N4.
"""

import sys
from collections.abc import Iterable

# The forbidden modules of the two hidden-data contracts in pyproject.toml.
SCORING_MODULES = (
    "devteam.benchmark.fetch",
    "devteam.benchmark.split",
    "devteam.benchmark.freeze",
    "devteam.scoring",
    "devteam.evaluation.metrics",
    "devteam.evaluation.report",
)


class ScoringModuleLoadedError(RuntimeError):
    """A scoring module is loaded in the process that is about to start a run."""


def scoring_modules_in(module_names: Iterable[str]) -> list[str]:
    """Return the names in `module_names` that are scoring modules, sorted.

    A name counts if it is one of `SCORING_MODULES` or a module inside one of them.
    """
    return sorted(
        name
        for name in module_names
        if any(name == scoring or name.startswith(scoring + ".") for scoring in SCORING_MODULES)
    )


def check_no_scoring_module_loaded() -> None:
    """Raise `ScoringModuleLoadedError` if this process has loaded a scoring module."""
    loaded = scoring_modules_in(list(sys.modules))  # a copy: another thread may import
    if loaded:
        raise ScoringModuleLoadedError(
            f"a run cannot start in a process that has loaded scoring code: "
            f"{', '.join(loaded)}. Start runs from a process that never scores, such as "
            f"`devteam run`, `devteam eval` or `devteam serve`."
        )
