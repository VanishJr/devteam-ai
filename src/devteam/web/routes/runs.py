"""Pages for runs: the run list with the task form, starting a run, and one run.

- `GET /`: every run, newest first, and the form for a new task.
- `POST /runs`: builds a `TaskSpec` from the form. If it is not valid, the form comes back
  with the reasons and the text as typed (status 422). If it is, the engine runs
  `single-oneshot` and the browser is sent to the run page. The same form sent twice
  starts one run (`devteam.web.guards`).
- `GET /runs/{run_id}`: the code revision, where it came from (model, prompt version,
  tokens) and what happened when the sandbox loaded it.

If the read model cannot read the database, a page says so with the reason (status 503 on
the run page; the home page still shows the form).

Requirements (docs/requirements.md): F1, F14, F15.
"""

import ast
import logging
import re
import sqlite3
import uuid
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from devteam.domain.models import TaskSpec
from devteam.orchestrator.engine import EngineNotInstalledError, RunInterruptedError
from devteam.orchestrator.scoring_guard import ScoringModuleLoadedError
from devteam.storage.db import SchemaVersionError
from devteam.storage.queries import RunDetail

router = APIRouter()
logger = logging.getLogger(__name__)

VARIANT = "single-oneshot"  # the only variant v0.1 can run (backlog B-16)

# The read model cannot read the database. Besides SQLite and file errors it raises a
# RuntimeError (no database installed, another schema version, a missing or corrupted
# artifact) or a ValueError (a log it does not understand). One damaged run must not take
# the form away, so all of them become a message; the traceback goes to the server's log.
READ_ERRORS = (sqlite3.Error, OSError, RuntimeError, ValueError)
# The engine stopped before the run's first event, so there is no run.
START_ERRORS = (
    EngineNotInstalledError,
    ScoringModuleLoadedError,
    SchemaVersionError,
    sqlite3.Error,
    OSError,
)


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
    form_id: str = Form(""),
) -> Response:
    """Validate the form as a `TaskSpec`, start a run and go to its page.

    The form is checked first, so its errors show even when no run can start.
    """
    typed = {
        "specification": specification,
        "function_name": function_name,
        "parameters": parameters,
        "visible_examples": visible_examples,
        "held_back_checks": held_back_checks,
    }
    # A browser sends every line break of a text box as "\r\n".
    form = {field: text.replace("\r\n", "\n") for field, text in typed.items()}
    backend = request.app.state.backend
    errors = _broken_checks(form)
    try:
        spec = _task_spec(form)
    except ValidationError as error:
        errors = _messages(error, form) + errors
    if errors:
        return _home_page(request, form, errors, status_code=422)
    if backend.start_unavailable:
        return _home_page(request, form, [backend.start_unavailable], status_code=503)
    try:
        run_id = request.app.state.submissions.start_once(
            form_id or _new_form_id(),  # a request without a form page is always a new one
            spec.model_dump_json(),
            lambda: backend.start_run(spec, VARIANT),
        )
    except START_ERRORS as error:
        return _home_page(request, form, [f"The run could not start: {error}"], status_code=503)
    except RunInterruptedError as error:
        # The run is in the log without a final event; its page shows how far it got.
        cause = error.__cause__
        message = f"{error}. Cause: {type(cause).__name__}: {cause}"
        return _home_page(request, form, [message], 502, interrupted_run_id=error.run_id)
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
    except READ_ERRORS as error:
        logger.exception("run %s cannot be read", run_id)
        return templates.TemplateResponse(
            request, "unavailable.html", {"reason": str(error)}, status_code=503
        )
    context = {"run": run, "report_is_outdated": _report_is_outdated(run)}
    return templates.TemplateResponse(request, "run.html", context)


def _report_is_outdated(run: RunDetail) -> bool:
    """Return whether the last execution report is about an older revision than the last.

    That is so when a run stopped, or still is, between saving a revision and executing it.
    """
    for event in reversed(run.events):
        if event["type"] in ("load_checked", "execution_finished"):
            return False
        if event["type"] == "revision_created":
            return run.last_execution is not None
    return False


def _home_page(
    request: Request,
    form: dict[str, str],
    errors: list[str],
    status_code: int = 200,
    interrupted_run_id: str | None = None,
) -> Response:
    """Render the run list with the form, its values and its errors.

    `interrupted_run_id` is the run the errors are about, if there is one to look at.
    """
    backend = request.app.state.backend
    try:
        runs = sorted(backend.list_runs(), key=lambda run: run.started_at, reverse=True)
        runs_unavailable = None
    except READ_ERRORS as error:
        logger.exception("the run list cannot be read")
        runs, runs_unavailable = [], f"The run list is not available: {error}"
    context: dict[str, Any] = {
        "runs": runs,
        "runs_unavailable": runs_unavailable,
        "form": form,
        "form_id": _new_form_id(),
        "errors": errors,
        "interrupted_run_id": interrupted_run_id,
        "start_unavailable": backend.start_unavailable,
        "variant": VARIANT,
    }
    return request.app.state.templates.TemplateResponse(
        request, "home.html", context, status_code=status_code
    )


def _new_form_id() -> str:
    """Return a new id for one rendered form."""
    return uuid.uuid4().hex


def _task_spec(form: dict[str, str]) -> TaskSpec:
    """Build the task from the form; every check here is the one in `TaskSpec`.

    The signature is optional, but a parameter list without a function name is an error
    rather than silently dropped. Parameters are separated by commas; examples and checks
    by lines. Blank lines are ignored.
    """
    name = form["function_name"].strip()
    parameters = _split_parameters(form["parameters"])
    signature: dict[str, Any] | None = None
    if name or parameters:
        signature = {"name": name, "parameters": parameters}
    return TaskSpec.model_validate(
        {
            "specification": form["specification"],
            "signature": signature,
            "visible_examples": [line for _, line in _lines(form["visible_examples"])],
            "held_back_checks": [line for _, line in _lines(form["held_back_checks"])],
        }
    )


# One piece of a parameter list: a whole string in quotes, or a single character.
_PARAMETER_PIECE = re.compile(r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|.""", re.DOTALL)


def _split_parameters(text: str) -> list[str]:
    """Split a parameter list at its commas, but not at those inside brackets or strings.

    `a: dict[str, int], sep=","` has two parameters. Whether each one is valid is checked
    by `TaskSpec`.
    """
    parameters = [""]
    depth = 0  # how many brackets are open
    for piece in _PARAMETER_PIECE.findall(text):
        if piece == "," and depth == 0:
            parameters.append("")
            continue
        if piece in ("(", "[", "{"):
            depth += 1
        elif piece in (")", "]", "}"):
            depth -= 1
        parameters[-1] += piece
    return [parameter.strip() for parameter in parameters if parameter.strip()]


def _lines(text: str) -> list[tuple[int, str]]:
    """Return the non-blank lines of a text box, each with its line number in the box."""
    return [(n, line) for n, line in enumerate(text.split("\n"), start=1) if line.strip()]


def _broken_checks(form: dict[str, str]) -> list[str]:
    """Name every held-back check that is not Python on its own.

    Each line of the box becomes a check of its own, so a statement over several lines
    would be stored as pieces that can never pass. The checks are only parsed, never run.
    """
    messages = []
    for number, line in _lines(form["held_back_checks"]):
        try:
            ast.parse(line)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            messages.append(
                f"Held-back checks, line {number}: not a complete Python statement; "
                "write each check on one line, without indentation"
            )
    return messages


# The form field of each place in a `TaskSpec`.
FIELD_LABELS = {
    ("specification",): "Specification",
    ("signature",): "Function name or parameters",
    ("signature", "name"): "Function name",
    ("signature", "parameters"): "Parameters",
    ("visible_examples",): "Visible examples",
    ("held_back_checks",): "Held-back checks",
}


def _messages(error: ValidationError, form: dict[str, str]) -> list[str]:
    """Turn validation errors into one readable line each, named by form field."""
    messages = []
    for item in error.errors():
        location, index = item["loc"], None
        if location and isinstance(location[-1], int):  # one item of a list field
            location, index = location[:-1], location[-1]
        label = FIELD_LABELS.get(location, "Task")
        message = item["msg"]
        if location == ("signature", "name") and item["type"] == "string_pattern_mismatch":
            message = "enter a Python name, for example add"  # instead of the pattern
        if index is not None and location == ("signature", "parameters"):
            label += f", item {index + 1}"
        elif index is not None:
            label += f", line {_lines(form[str(location[0])])[index][0]}"
        messages.append(f"{label}: {message}")
    return messages
