"""Application factory and the `devteam serve` command.

The dashboard never talks to the database or the agents directly (implementation plan,
section 4.5). It calls three functions: `start_run` of the engine, and `list_runs` and
`get_run` of the read model. `create_app` takes them as one `Backend`, so a test can hand
in the fake read model, or a real engine built with the scripted LLM and the fake
sandbox.

`serve_command` is the body of `devteam serve`. It tries to build the real engine from the
settings and installs it for `start_run`. If that fails, for example because the prompt
templates do not exist before B-09 or no API key is set, the dashboard still starts: the
run list and run pages work, and the form says why no run can start.

Requirements (docs/requirements.md): F1, F14, F15.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates

from devteam.domain.models import TaskSpec
from devteam.storage.queries import RunDetail, RunSummary

TEMPLATES_DIR = Path(__file__).parent / "templates"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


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


def create_app(backend: Backend) -> FastAPI:
    """Build the dashboard application around `backend`."""
    from devteam.web.routes import runs

    app = FastAPI(title="DevTeam AI", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.backend = backend
    app.state.templates = Jinja2Templates(directory=TEMPLATES_DIR)
    app.include_router(runs.router)
    return app


def serve_command(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    """Start the dashboard and return the exit code of `devteam serve`."""
    import uvicorn

    from devteam.agents.templates import TemplateError
    from devteam.config import Settings, SettingsError
    from devteam.orchestrator.engine import install_engine
    from devteam.orchestrator.launch import build_engine

    start_unavailable = None
    try:
        install_engine(build_engine(Settings()))
    except (SettingsError, TemplateError, OSError) as error:
        start_unavailable = f"Runs cannot start: {error}"
    print(f"DevTeam AI dashboard on http://{host}:{port} (stop with Ctrl+C)")
    uvicorn.run(create_app(real_backend(start_unavailable)), host=host, port=port)
    return 0
