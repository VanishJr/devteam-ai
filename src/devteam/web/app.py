"""Application factory and the `devteam serve` command.

The dashboard never talks to the database or the agents directly (implementation plan,
section 4.5). It calls three functions: `start_run` of the engine, and `list_runs` and
`get_run` of the read model. `create_app` takes them as one `Backend`, so a test can hand
in the fake read model, or a real engine built with the scripted LLM and the fake
sandbox.

`serve_command` is the body of `devteam serve`. It hands the database of the settings to the
read model, then tries to build the real engine and installs it for `start_run`. If no
engine can be built, for example because the prompt templates do not exist before B-09 or
no API key is set, the dashboard still starts: the run list and run pages work, and the
form says why no run can start. Only invalid or unreadable settings stop the command,
because without settings there is no database to show either.

Requirements (docs/requirements.md): F1, F14, F15.
"""

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from devteam.domain.models import TaskSpec
from devteam.storage.queries import RunDetail, RunSummary
from devteam.web.guards import Submissions, refuse_foreign_origin

TEMPLATES_DIR = Path(__file__).parent / "templates"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
# The names of this computer in the address bar, for the default host.
LOCAL_HOSTS = ("127.0.0.1", "localhost")
ALL_INTERFACES = ("0.0.0.0", "::")


@dataclass(frozen=True)
class Backend:
    """The three functions the dashboard calls, and why runs cannot start, if they cannot.

    `start_unavailable` is None when runs can start. Otherwise it is one sentence that the
    form shows instead of starting a run.
    """

    start_run: Callable[[TaskSpec, str], str]
    list_runs: Callable[[], list[RunSummary]]
    get_run: Callable[[str], RunDetail]
    start_unavailable: str | None = None


def real_backend(start_unavailable: str | None = None) -> Backend:
    """Return the backend made of the real engine and the real read model."""
    from devteam.orchestrator import engine
    from devteam.storage import queries

    return Backend(
        start_run=engine.start_run,
        list_runs=queries.list_runs,
        get_run=queries.get_run,
        start_unavailable=start_unavailable,
    )


def create_app(backend: Backend, allowed_hosts: Sequence[str] = LOCAL_HOSTS) -> FastAPI:
    """Build the dashboard application around `backend`.

    Only requests to one of `allowed_hosts` are answered, and only the dashboard's own
    pages can submit a form (`devteam.web.guards`).
    """
    from devteam.web.routes import runs

    app = FastAPI(
        title="DevTeam AI",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(refuse_foreign_origin)],
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts), www_redirect=False)
    app.state.backend = backend
    app.state.submissions = Submissions()
    app.state.templates = Jinja2Templates(directory=TEMPLATES_DIR)
    app.include_router(runs.router)
    return app


def allowed_hosts_for(host: str) -> list[str]:
    """Return the host names that requests may use when the dashboard is served on `host`.

    On all interfaces the names of this computer in the network are not known, so every
    name is allowed. Whoever chooses that lets the network start runs, and gives up the
    protection against a website that points its own name at this computer.
    """
    if host in ALL_INTERFACES:
        return ["*"]
    return [f"[{host}]" if ":" in host else host, *LOCAL_HOSTS]  # an IPv6 address has brackets


def _variable(setting: object) -> str:
    """Return the environment variable of a setting; the API keys are named by it already."""
    name = str(setting)
    return name if name.isupper() else f"DEVTEAM_{name.upper()}"


def serve_command(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    """Start the dashboard and return the exit code of `devteam serve`.

    0 when the dashboard was stopped, 1 when the settings are invalid or not readable.
    """
    import uvicorn

    from devteam.agents.templates import TemplateError
    from devteam.config import Settings, SettingsError
    from devteam.orchestrator.engine import install_engine
    from devteam.orchestrator.launch import build_engine, database_path
    from devteam.storage.queries import install_database

    try:
        settings = Settings()
    except ValidationError as error:
        # Without the value itself: it could be a secret in the wrong variable.
        problems = [f"{_variable(item['loc'][0])}: {item['msg']}" for item in error.errors()]
        print(f"devteam serve: invalid settings: {'; '.join(problems)}", file=sys.stderr)
        return 1
    except (OSError, UnicodeDecodeError) as error:  # for example a .env saved as UTF-16
        print(f"devteam serve: cannot read the settings: {error}", file=sys.stderr)
        return 1
    install_database(database_path(settings))
    start_unavailable = None
    try:
        install_engine(build_engine(settings))
    except (SettingsError, TemplateError, OSError) as error:
        start_unavailable = f"Runs cannot start: {error}"
    print(f"DevTeam AI dashboard on http://{host}:{port} (stop with Ctrl+C)")
    app = create_app(real_backend(start_unavailable), allowed_hosts_for(host))
    uvicorn.run(app, host=host, port=port)
    return 0
