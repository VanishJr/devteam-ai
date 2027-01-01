"""Starting the engine from the settings, for `devteam run` and `devteam serve`.

- `database_path(settings)`: the SQLite file of the event log, the artifacts and the call
  log. The dashboard (B-20) gives the same path to the read model.
- `build_engine(settings)`: the one place that builds the real engine. `devteam run` uses
  it here; `devteam serve` (B-20) hands its engine to `install_engine` at startup.
- `run_command(task_id, variant)`: the body of `devteam run`. The CLI calls only this
  function, so the import contracts check everything the command loads.

If the prompt templates do not load (`load_templates`), `build_engine` raises
`TemplateError` before it creates anything, so neither command can start a run.

`devteam run` makes one benchmark run outside a sweep (`Engine.run_public_task`). An
unknown or loop variant, a task that is not a dev task, a task without a readable public
record, settings that break benchmark mode, missing templates, a missing key or a state
folder that cannot be made stop it before the run: one line on stderr, exit code 1,
nothing written, no provider called. A run interrupted by a provider or Docker failure
prints its run id (B-25).

`devteam run` accepts only tasks in `splits/dev.txt` (`_dev_list_refusal`). Templates are
developed on the dev set only (AGENTS.md rule 1), and the protocol is tagged before the
first model call on a held-out task, so a manual run of a held-out or extension task
could not be undone. Those tasks are run only by the sweep runner (B-18) in an official
sweep. The check is in this command, not in the engine, which the sweep runner uses too.

Requirements (docs/requirements.md): F3, F12, E2.
"""

import sys
from contextlib import closing
from pathlib import Path

from devteam.agents.single import SingleAgent
from devteam.agents.templates import TemplateError, load_templates
from devteam.benchmark.public import SplitName, load_public_task, load_task_ids
from devteam.config import Settings, SettingsError
from devteam.llm.anthropic_adapter import AnthropicAdapter
from devteam.orchestrator.configs import get_variant
from devteam.orchestrator.engine import Engine, RunInterruptedError
from devteam.sandbox.docker_runner import DockerSandbox
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

DATABASE_NAME = "devteam.db"
# The frozen lists in splits/. `devteam run` reads all three and accepts only dev tasks.
DEV_LIST: SplitName = "dev"
OTHER_LISTS: tuple[SplitName, ...] = ("heldout_100", "extension")
DEV_TASKS_ONLY = (
    f"`devteam run` accepts only tasks in splits/{DEV_LIST}.txt; held-out and extension "
    "tasks are run only by the sweep runner in an official sweep (B-18)"
)


def database_path(settings: Settings) -> Path:
    """Return the database file in the state folder of the settings."""
    return settings.state_dir / DATABASE_NAME


def build_engine(settings: Settings) -> Engine:
    """Build the engine from the settings.

    Raises `TemplateError` if the prompt templates do not load (`load_templates`) and
    `SettingsError` if the provider or its key is not usable. Both happen before the
    database folder is created.
    """
    templates = load_templates()
    adapter = AnthropicAdapter.from_settings(settings)
    database = database_path(settings)
    database.parent.mkdir(parents=True, exist_ok=True)
    return Engine(
        database=database,
        client=adapter,
        call_parameters=adapter.call_parameters,
        token_cap=settings.token_cap_per_run,
        sandbox=DockerSandbox(),
        sandbox_limits=settings.sandbox_limits(),
        code_author=SingleAgent(templates),
    )


def run_command(task_id: int, variant: str) -> int:
    """Run `variant` on the dev task `task_id` and return the exit code of `devteam run`.

    0 when the run reached its end (ready for review, failed or budget exhausted), 1 when
    it was refused before it started or was interrupted. The task is checked against the
    frozen lists before its public record is read.
    """
    try:
        config = get_variant(variant)
    except ValueError as error:
        return _refuse(str(error))
    if config.iterative:
        return _refuse(
            f"{variant} needs the loop, which arrives with B-22; only single-oneshot runs in v0.1"
        )
    refusal = _dev_list_refusal(task_id)
    if refusal is not None:
        return _refuse(refusal)
    try:
        task = load_public_task(task_id)
    except (OSError, ValueError) as error:  # no record, a bad record, a folder not readable
        return _refuse(str(error))
    settings = Settings()
    try:
        settings.check_benchmark_mode()
        engine = build_engine(settings)
    except (SettingsError, TemplateError, OSError) as error:
        return _refuse(str(error))
    try:
        run_id = engine.run_public_task(task, config.name)
    except RunInterruptedError as error:
        cause = error.__cause__
        return _refuse(f"{error}. Cause: {type(cause).__name__}: {cause}")
    database = database_path(settings)
    print(f"run {run_id}: {_last_event_type(database, run_id)} (database {database})")
    return 0


def _dev_list_refusal(task_id: int) -> str | None:
    """Return why `devteam run` may not run the task, or None if it is a dev task.

    The three frozen lists are read through `devteam.benchmark.public` only, the run-time
    side. A list that cannot be read refuses every task (fail closed): before the freeze
    of B-09 there are no lists, so no task runs. A task in the held-out or the extension
    list is refused even if a damaged dev list names it too.

    A list that can be read is trusted as it is, an empty one too: that the frozen lists
    are unchanged is checked by their recorded hashes (`tests/unit/test_frozen_lists.py`).
    """
    task_ids: dict[SplitName, list[int]] = {}
    for name in (DEV_LIST, *OTHER_LISTS):
        try:
            task_ids[name] = load_task_ids(name)
        except (OSError, ValueError) as error:  # missing, not readable, not whole numbers
            return f"cannot check task {task_id} against splits/{name}.txt: {error}"
    for name in OTHER_LISTS:
        if task_id in task_ids[name]:
            return f"task {task_id} is in splits/{name}.txt. {DEV_TASKS_ONLY}"
    if task_id not in task_ids[DEV_LIST]:
        return f"task {task_id} is in none of the lists in splits/. {DEV_TASKS_ONLY}"
    return None


def _refuse(message: str) -> int:
    """Print why the command stops, without a traceback, and return exit code 1."""
    print(f"devteam run: {message}", file=sys.stderr)
    return 1


def _last_event_type(database: Path, run_id: str) -> str:
    """Return the type of the last event of the run, which says how it ended."""
    with closing(connect(database)) as conn:
        return EventLog(conn).read_run(run_id)[-1].event_type
