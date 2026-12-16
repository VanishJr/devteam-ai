"""Starting the engine from the settings, for `devteam run` and `devteam serve`.

- `database_path(settings)`: the SQLite file of the event log, the artifacts and the call
  log. The dashboard (B-20) gives the same path to the read model.
- `build_engine(settings)`: the one place that builds the real engine. `devteam run` uses
  it here; `devteam serve` (B-20) hands its engine to `install_engine` at startup.
- `run_command(task_id, variant)`: the body of `devteam run`. The CLI calls only this
  function, so the import contracts check everything the command loads.

Until the templates are written after B-09, `build_engine` raises `TemplateError` before
it creates anything, so neither command can start a run.

`devteam run` makes one benchmark run outside a sweep (`Engine.run_public_task`). An
unknown or loop variant, a task without a readable public record, settings that break
benchmark mode, missing templates, a missing key or a state folder that cannot be made
stop it before the run: one line on stderr, exit code 1, nothing written, no provider
called. A run interrupted by a provider or Docker failure prints its run id (B-25).

Requirements (docs/requirements.md): F3, F12, E2.
"""

import sys
from contextlib import closing
from pathlib import Path

from devteam.agents.single import SingleAgent
from devteam.agents.templates import TemplateError, load_templates
from devteam.benchmark.public import load_public_task
from devteam.config import Settings, SettingsError
from devteam.llm.anthropic_adapter import AnthropicAdapter
from devteam.orchestrator.configs import get_variant
from devteam.orchestrator.engine import Engine, RunInterruptedError
from devteam.sandbox.docker_runner import DockerSandbox
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

DATABASE_NAME = "devteam.db"


def database_path(settings: Settings) -> Path:
    """Return the database file in the state folder of the settings."""
    return settings.state_dir / DATABASE_NAME


def build_engine(settings: Settings) -> Engine:
    """Build the engine from the settings.

    Raises `TemplateError` if the prompt templates are missing and `SettingsError` if the
    provider or its key is not usable. Both happen before the database folder is created.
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
    """Run `variant` on the public task `task_id` and return the exit code of `devteam run`.

    0 when the run reached its end (ready for review, failed or budget exhausted), 1 when
    it was refused before it started or was interrupted.
    """
    try:
        config = get_variant(variant)
    except ValueError as error:
        return _refuse(str(error))
    if config.iterative:
        return _refuse(
            f"{variant} needs the loop, which arrives with B-22; only single-oneshot runs in v0.1"
        )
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


def _refuse(message: str) -> int:
    """Print why the command stops, without a traceback, and return exit code 1."""
    print(f"devteam run: {message}", file=sys.stderr)
    return 1


def _last_event_type(database: Path, run_id: str) -> str:
    """Return the type of the last event of the run, which says how it ended."""
    with closing(connect(database)) as conn:
        return EventLog(conn).read_run(run_id)[-1].event_type
