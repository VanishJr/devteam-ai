"""Pages for runs: the run list with the task form, starting a run, and one run.

- `GET /`: every run, newest first, and the form for a new task.
- `POST /runs`: builds a `TaskSpec` from the form. If it is not valid, the form comes back
  with the reasons and the text as typed (status 422). If it is, the engine runs
  `single-oneshot` and the browser is sent to the run page.
- `GET /runs/{run_id}`: the code revision, where it came from (model, prompt version,
  tokens) and what happened when the sandbox loaded it.

Requirements (docs/requirements.md): F1, F14, F15.
"""

from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from devteam.domain.models import TaskSpec
from devteam.orchestrator.engine import EngineNotInstalledError, RunInterruptedError

router = APIRouter()

VARIANT = "single-oneshot"  # the only variant v0.1 can run (backlog B-16)


@router.get("/", response_class=HTMLResponse)
def home(request: Request) -> Response:
    """Show the run list and an empty form."""
    return _home_page(request, form={}, errors=[])


@router.post("/runs", response_class=HTMLResponse)
def submit_task(
    request: Request,
    specification: str = Form(""),
    function_name: str = Form(""),
    parameters: str = Form(""),
    visible_examples: str = Form(""),
    held_back_checks: str = Form(""),
) -> Response:
    """Validate the form as a `TaskSpec`, start a run and go to its page.

    The form is checked first, so its errors show even when no run can start.
    """
    form = {
        "specification": specification,
        "function_name": function_name,
        "parameters": parameters,
        "visible_examples": visible_examples,
        "held_back_checks": held_back_checks,
    }
    backend = request.app.state.backend
    try:
        spec = _task_spec(form)
    except ValidationError as error:
        return _home_page(request, form, _messages(error), status_code=422)
    if backend.start_unavailable:
        return _home_page(request, form, [backend.start_unavailable], status_code=503)
    try:
        run_id = backend.start_run(spec, VARIANT)
    except EngineNotInstalledError as error:
        return _home_page(request, form, [f"Runs cannot start: {error}"], status_code=503)
    except RunInterruptedError as error:
        # The run is in the log without a final event; its page shows how far it got.
        return _home_page(request, form, [f"{error}. Cause: {error.__cause__}"], 502)
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(request: Request, run_id: str) -> Response:
    """Show one run, or a 404 page if there is no such run."""
    templates = request.app.state.templates
    try:
        run = request.app.state.backend.get_run(run_id)
    except KeyError:
        return templates.TemplateResponse(
            request, "not_found.html", {"run_id": run_id}, status_code=404
        )
    return templates.TemplateResponse(request, "run.html", {"run": run})


def _home_page(
    request: Request, form: dict[str, str], errors: list[str], status_code: int = 200
) -> Response:
    """Render the run list with the form, its values and its errors."""
    backend = request.app.state.backend
    try:
        runs = sorted(backend.list_runs(), key=lambda run: run.started_at, reverse=True)
        runs_unavailable = None
    except NotImplementedError as error:  # the real read model is not written yet
        runs, runs_unavailable = [], f"The run list is not available yet: {error}"
    context: dict[str, Any] = {
        "runs": runs,
        "runs_unavailable": runs_unavailable,
        "form": form,
        "errors": errors,
        "start_unavailable": backend.start_unavailable,
        "variant": VARIANT,
    }
    return request.app.state.templates.TemplateResponse(
        request, "home.html", context, status_code=status_code
    )


def _task_spec(form: dict[str, str]) -> TaskSpec:
    """Build the task from the form; every check is the one in `TaskSpec`.

    The signature is optional, but a parameter list without a function name is an error
    rather than silently dropped. Parameters are separated by commas; examples and checks
    by lines. Blank lines are ignored.
    """
    name = form["function_name"].strip()
    parameters = [item.strip() for item in form["parameters"].split(",") if item.strip()]
    signature: dict[str, Any] | None = None
    if name or parameters:
        signature = {"name": name, "parameters": parameters}
    return TaskSpec.model_validate(
        {
            "specification": form["specification"],
            "signature": signature,
            "visible_examples": _lines(form["visible_examples"]),
            "held_back_checks": _lines(form["held_back_checks"]),
        }
    )


def _lines(text: str) -> list[str]:
    """Return the non-blank lines of a text box."""
    return [line for line in text.splitlines() if line.strip()]


FIELD_LABELS = {
    "specification": "Specification",
    "signature": "Function",
    "visible_examples": "Visible examples",
    "held_back_checks": "Held-back checks",
}


def _messages(error: ValidationError) -> list[str]:
    """Turn validation errors into one readable line each, named by form field."""
    messages = []
    for item in error.errors():
        location = item["loc"]
        label = FIELD_LABELS.get(str(location[0]), str(location[0])) if location else "Task"
        if len(location) > 1 and isinstance(location[1], int):
            label += f", line {location[1] + 1}"
        messages.append(f"{label}: {item['msg']}")
    return messages
