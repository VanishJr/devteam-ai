"""Tests of the first dashboard page (backlog B-20).

The pages are driven with FastAPI's test client. Most tests use the fake read model
(tests/conftest.py). One test starts a real run through the form: the real engine with
the scripted LLM and the fake sandbox, so no network, no Docker and no code is run. Its
pages come from the real read model.
"""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from devteam.agents.templates import TemplateError
from devteam.config import Settings
from devteam.domain.events import LoadChecked, RevisionCreated, TaskSubmitted, read_event
from devteam.domain.models import CodeRevision, ExecutionReport, TaskSpec, TaskView
from devteam.llm.client import LLMRequest, RequestPart, TokenUsage
from devteam.llm.fake import ScriptedLLM, Session, SessionStep
from devteam.orchestrator import engine as engine_module
from devteam.orchestrator.engine import Engine, RunInterruptedError, install_engine
from devteam.orchestrator.roles import MalformedOutputError, ModelCall
from devteam.orchestrator.scoring_guard import ScoringModuleLoadedError
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.fake import FakeSandbox
from devteam.storage import queries
from devteam.storage.db import SchemaVersionError, connect
from devteam.storage.event_log import EventLog
from devteam.storage.queries import DatabaseNotInstalledError, RunDetail
from devteam.web import app as app_module
from devteam.web.app import Backend, allowed_hosts_for, create_app, real_backend

CODE = "def add(a, b):\n    return a + b\n"
DASHBOARD = "http://127.0.0.1:8000"
STARTED_AT = datetime(2026, 12, 4, 9, 30, tzinfo=UTC)
VALID_FORM = {
    "specification": "Write add(a, b) that returns the sum of two numbers.",
    "function_name": "add",
    "parameters": "a, b",
    "visible_examples": "add(1, 2) == 3\n",
    "held_back_checks": "assert add(-1, 1) == 0\n\nassert add(0, 0) == 0",
}


def report(load_error: str | None = None, end_reason: str = "completed") -> ExecutionReport:
    """An execution report of a load with no test."""
    return ExecutionReport(
        load_error=load_error, results=[], end_reason=end_reason, duration_s=0.12, image="fake"
    )


def finished_run(run_id: str = "run-7", **changes: object) -> RunDetail:
    """A run that is ready for review, as the read model would return it."""
    fields: dict[str, object] = {
        "run_id": run_id,
        "task_title": "Sum of two numbers",
        "variant": "single-oneshot",
        "state": "ready_for_review",
        "tokens_used": 1200,
        "started_at": STARTED_AT,
        "events": [
            {"type": "task_submitted", "time": "2026-12-04T09:30:00Z", "payload": {}},
            {"type": "revision_created", "time": "2026-12-04T09:30:05Z", "payload": {}},
            {"type": "load_checked", "time": "2026-12-04T09:30:06Z", "payload": {}},
        ],
        "revisions": [CODE],
        "last_execution": report(),
        "provenance": {
            "model_id": "model-x",
            "prompt_version": "single-v1",
            "tokens": {"single": 1200},
        },
    }
    return RunDetail(**(fields | changes))


def fake_backend(fake_read_model, start_unavailable: str | None = None) -> Backend:
    """A backend made only of the fake read model."""
    return Backend(
        start_run=fake_read_model.start_run,
        list_runs=fake_read_model.list_runs,
        get_run=fake_read_model.get_run,
        start_unavailable=start_unavailable,
    )


def browser(backend: Backend) -> TestClient:
    """A test client that opens the dashboard under its own address, like a browser."""
    return TestClient(create_app(backend), base_url=DASHBOARD)


def starting(start_run) -> Backend:
    """A backend with no runs whose `start_run` is the given function."""
    return Backend(start_run, list_runs=lambda: [], get_run=lambda run_id: finished_run(run_id))


@pytest.fixture
def client(fake_read_model) -> TestClient:
    """A test client of the dashboard on the empty fake read model."""
    return browser(fake_backend(fake_read_model))


# --- run list ---


def test_the_home_page_lists_every_run_newest_first(client, fake_read_model) -> None:
    fake_read_model.add_run(finished_run("run-old", task_title="Older task"))
    fake_read_model.add_run(
        finished_run(
            "run-new", task_title="Newer task", started_at=datetime(2026, 12, 5, tzinfo=UTC)
        )
    )

    page = client.get("/")

    assert page.status_code == 200
    assert 'href="/runs/run-new"' in page.text
    assert 'href="/runs/run-old"' in page.text
    assert page.text.index("Newer task") < page.text.index("Older task")
    assert "ready_for_review" in page.text


def test_the_home_page_says_when_there_are_no_runs(client) -> None:
    page = client.get("/")

    assert page.status_code == 200
    assert "No runs yet." in page.text
    assert '<form method="post" action="/runs">' in page.text


READ_ERRORS = [
    DatabaseNotInstalledError("no database is installed"),
    SchemaVersionError("the database has schema version 1"),
    sqlite3.OperationalError("database is locked"),
    PermissionError("the state folder is not accessible"),
    RuntimeError("an artifact is missing from the store"),
    ValueError("the run starts with attempt_started"),
]


@pytest.mark.parametrize("error", READ_ERRORS)
def test_an_unreadable_database_is_explained_and_the_form_still_works(error) -> None:
    def fail(*args):
        raise error

    client = browser(Backend(lambda spec, variant: "run-1", list_runs=fail, get_run=fail))

    home, run = client.get("/"), client.get("/runs/run-1")

    assert home.status_code == 200
    assert f"The run list is not available: {error}" in home.text
    assert "<form" in home.text
    assert run.status_code == 503
    assert f"The run cannot be read: {error}" in run.text


# --- the form ---


def test_a_valid_task_starts_a_run_and_goes_to_its_page(client, fake_read_model) -> None:
    response = client.post("/runs", data=VALID_FORM, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/runs/fake-run-1"
    started = fake_read_model.get_run("fake-run-1")
    assert started.task_title == VALID_FORM["specification"]
    assert started.variant == "single-oneshot"


def test_the_form_builds_the_task_spec_field_by_field(fake_read_model) -> None:
    seen = []

    def start_run(spec, variant):
        seen.append((spec, variant))
        return fake_read_model.start_run(spec, variant)

    backend = Backend(start_run, fake_read_model.list_runs, fake_read_model.get_run)

    browser(backend).post("/runs", data=VALID_FORM, follow_redirects=False)

    spec, variant = seen[0]
    assert variant == "single-oneshot"
    assert spec.signature.name == "add"
    assert spec.signature.parameters == ["a", "b"]
    assert spec.visible_examples == ["add(1, 2) == 3"]
    assert spec.held_back_checks == ["assert add(-1, 1) == 0", "assert add(0, 0) == 0"]


def test_a_task_without_a_signature_is_valid(client, fake_read_model) -> None:
    form = {"specification": "Reverse a string."}

    response = client.post("/runs", data=form, follow_redirects=False)

    assert response.status_code == 303
    assert fake_read_model.get_run("fake-run-1").task_title == "Reverse a string."


@pytest.mark.parametrize(
    ("form", "message"),
    [
        ({"specification": "   "}, "Specification:"),
        ({"specification": "x" * 4001}, "Specification:"),
        ({"specification": "Add.", "parameters": "a, b"}, "Function"),
        ({"specification": "Add.", "function_name": "class"}, "Function"),
        ({"specification": "Add.", "function_name": "add", "parameters": "a, a"}, "Function"),
    ],
)
def test_an_invalid_task_comes_back_with_the_reason(client, fake_read_model, form, message):
    response = client.post("/runs", data=form)

    assert response.status_code == 422
    assert '<ul class="errors">' in response.text
    assert message in response.text
    assert fake_read_model.list_runs() == []


def test_an_invalid_task_keeps_what_was_typed(client) -> None:
    form = VALID_FORM | {"function_name": "1add"}

    response = client.post("/runs", data=form)

    assert response.status_code == 422
    assert "Write add(a, b) that returns the sum of two numbers." in response.text
    assert 'value="1add"' in response.text
    assert "assert add(-1, 1) == 0" in response.text


def test_the_validation_is_the_one_of_task_spec(client) -> None:
    # What TaskSpec rejects, the form rejects. The page adds one check of its own: each line
    # of the held-back checks is a whole statement, because the page cuts the box into lines.
    with pytest.raises(ValidationError):
        TaskSpec(specification="   ")
    assert client.post("/runs", data={"specification": "   "}).status_code == 422


def test_no_run_starts_when_the_engine_is_not_available(fake_read_model) -> None:
    backend = fake_backend(fake_read_model, start_unavailable="Runs cannot start: no templates")
    client = browser(backend)

    home = client.get("/")
    response = client.post("/runs", data=VALID_FORM)

    assert "Runs cannot start: no templates" in home.text
    assert response.status_code == 503
    assert fake_read_model.list_runs() == []


def test_form_errors_show_even_when_the_engine_is_not_available(fake_read_model) -> None:
    backend = fake_backend(fake_read_model, start_unavailable="Runs cannot start: no templates")

    response = browser(backend).post("/runs", data={"specification": "  "})

    assert response.status_code == 422
    assert "Specification:" in response.text


def test_an_interrupted_run_is_reported_on_the_form() -> None:
    def start_run(spec, variant):
        raise RunInterruptedError("run-9") from TimeoutError()  # an error without a text

    response = browser(starting(start_run)).post("/runs", data=VALID_FORM)

    assert response.status_code == 502
    assert "Cause: TimeoutError" in response.text
    assert 'href="/runs/run-9"' in response.text


@pytest.mark.parametrize(
    "error",
    [
        sqlite3.OperationalError("database is locked"),
        SchemaVersionError("the database is newer"),
        ScoringModuleLoadedError("a scoring module is loaded"),
    ],
)
def test_a_run_that_cannot_start_keeps_what_was_typed(error) -> None:
    def start_run(spec, variant):
        raise error

    response = browser(starting(start_run)).post("/runs", data=VALID_FORM)

    assert response.status_code == 503
    assert f"The run could not start: {error}" in response.text
    assert VALID_FORM["specification"] in response.text


def submitted_spec(**fields: str) -> TaskSpec:
    """Submit the form with `fields` and return the task the engine gets."""
    seen = []

    def start_run(spec, variant):
        seen.append(spec)
        return "run-1"

    form = {"specification": "Add."} | fields
    response = browser(starting(start_run)).post("/runs", data=form, follow_redirects=False)
    assert response.status_code == 303, response.text
    return seen[0]


def test_line_breaks_of_a_browser_are_stored_as_newlines() -> None:
    # 2,000 lines of one character: 3,999 characters, but 5,998 as a browser sends them.
    lines = ["x"] * 2000

    spec = submitted_spec(
        specification="\r\n".join(lines), held_back_checks="assert f(1)\r\nassert f(2)\r\n"
    )

    assert spec.specification == "\n".join(lines)
    assert spec.held_back_checks == ["assert f(1)", "assert f(2)"]


@pytest.mark.parametrize(
    ("text", "parameters"),
    [
        ("a, b=2,", ["a", "b=2"]),
        ("a: dict[str, int], b", ["a: dict[str, int]", "b"]),
        ("n=(1, (2, 3)), *, key=None", ["n=(1, (2, 3))", "*", "key=None"]),
        ("sep=',', end=\")\", c=1", ["sep=','", 'end=")"', "c=1"]),
        (r"quote='\'', b=1", [r"quote='\''", "b=1"]),
    ],
)
def test_parameters_are_split_only_between_parameters(text, parameters) -> None:
    assert submitted_spec(function_name="f", parameters=text).signature.parameters == parameters


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"parameters": "a, b"}, "Function name: enter a Python name"),
        ({"function_name": "f", "parameters": "a, " + "b" * 201}, "Parameters, item 2:"),
        ({"function_name": "f", "parameters": "a, a"}, "Function name or parameters: "),
        ({"visible_examples": "f(1)\n\n\n" + "x" * 501}, "Visible examples, line 4:"),
        ({"held_back_checks": "f(1)\n\n\n#" + "x" * 1000}, "Held-back checks, line 4:"),
        (
            {"held_back_checks": "assert f(0)\n\nfor i in range(3):\n    assert f(i) == i"},
            "Held-back checks, line 3: not a complete Python statement",
        ),
    ],
)
def test_an_error_names_the_field_and_the_line_as_typed(client, fields, message) -> None:
    response = client.post("/runs", data={"specification": "Add."} | fields)

    assert response.status_code == 422
    assert f"<li>{message}" in response.text


# --- one form, one run ---


def form_id_of(page) -> str:
    """Return the hidden id of the form on a page."""
    return page.text.split('name="form_id" value="')[1].split('"')[0]


def test_a_double_click_starts_one_run() -> None:
    started, go_on = threading.Event(), threading.Event()
    runs = []

    def start_run(spec, variant):
        runs.append(spec)
        started.set()
        assert go_on.wait(timeout=10)
        return f"run-{len(runs)}"

    client = browser(starting(start_run))
    form = VALID_FORM | {"form_id": form_id_of(client.get("/"))}

    def submit():
        return client.post("/runs", data=form, follow_redirects=False)

    with ThreadPoolExecutor() as pool:
        first = pool.submit(submit)
        assert started.wait(timeout=10)
        second = pool.submit(submit)
        with pytest.raises(TimeoutError):  # it waits for the first run, which still goes on
            second.result(timeout=0.5)
        go_on.set()
        answers = [first.result(timeout=10), second.result(timeout=10)]

    assert [answer.headers["location"] for answer in answers] == ["/runs/run-1", "/runs/run-1"]
    assert len(runs) == 1


def test_another_form_or_an_edited_task_starts_another_run(client, fake_read_model) -> None:
    form = VALID_FORM | {"form_id": form_id_of(client.get("/"))}
    edited = form | {"specification": "Another task."}
    new_page = form | {"form_id": form_id_of(client.get("/"))}

    for data in (form, edited, new_page):
        client.post("/runs", data=data, follow_redirects=False)

    assert len(fake_read_model.list_runs()) == 3


def test_a_form_whose_run_failed_to_start_can_be_sent_again() -> None:
    answers = [sqlite3.OperationalError("database is locked"), "run-1"]

    def start_run(spec, variant):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    client = browser(starting(start_run))
    form = VALID_FORM | {"form_id": "one"}

    assert client.post("/runs", data=form).status_code == 503
    assert client.post("/runs", data=form, follow_redirects=False).status_code == 303


def test_reloading_the_page_of_an_interrupted_run_starts_no_second_run() -> None:
    runs = []

    def start_run(spec, variant):
        runs.append(spec)
        raise RunInterruptedError(f"run-{len(runs)}") from TimeoutError()

    client = browser(starting(start_run))
    form = VALID_FORM | {"form_id": "one"}

    pages = [client.post("/runs", data=form) for _ in range(2)]

    assert [page.status_code for page in pages] == [502, 502]
    assert 'href="/runs/run-1"' in pages[1].text
    assert len(runs) == 1


# --- other websites ---


@pytest.mark.parametrize("origin", ["https://evil.example", "http://127.0.0.1:9000", "null"])
def test_another_website_cannot_start_a_run(client, fake_read_model, origin) -> None:
    response = client.post("/runs", data=VALID_FORM, headers={"Origin": origin})

    assert response.status_code == 403
    assert fake_read_model.list_runs() == []


def test_the_dashboard_itself_can_start_a_run(client) -> None:
    response = client.post(
        "/runs", data=VALID_FORM, headers={"Origin": DASHBOARD}, follow_redirects=False
    )

    assert response.status_code == 303


def test_a_foreign_host_name_is_refused(client, fake_read_model) -> None:
    headers = {"Host": "evil.example", "Origin": "http://evil.example"}

    assert client.get("/", headers=headers).status_code == 400
    assert client.post("/runs", data=VALID_FORM, headers=headers).status_code == 400
    assert fake_read_model.list_runs() == []


@pytest.mark.parametrize(
    ("host", "address"),
    [
        ("127.0.0.1", "localhost:8000"),
        ("192.168.1.5", "192.168.1.5:8000"),
        ("::1", "[::1]:8000"),
        ("0.0.0.0", "my-computer:8000"),
    ],
)
def test_the_dashboard_answers_under_the_host_it_is_served_on(fake_read_model, host, address):
    app = create_app(fake_backend(fake_read_model), allowed_hosts_for(host))

    assert TestClient(app, base_url=f"http://{address}").get("/").status_code == 200


# --- run page ---


def test_the_run_page_shows_code_provenance_and_load_result(client, fake_read_model) -> None:
    fake_read_model.add_run(finished_run())

    page = client.get("/runs/run-7")

    assert page.status_code == 200
    assert "def add(a, b):" in page.text
    assert "model-x" in page.text
    assert "single-v1" in page.text
    assert "single: 1200" in page.text
    assert "The code loaded in the sandbox." in page.text
    assert "revision_created" in page.text


def test_the_run_page_shows_a_load_error(client, fake_read_model) -> None:
    fake_read_model.add_run(finished_run(last_execution=report("SyntaxError: invalid syntax")))

    page = client.get("/runs/run-7")

    assert "The code did not load." in page.text
    assert "SyntaxError: invalid syntax" in page.text


@pytest.mark.parametrize("end_reason", ["timeout", "out_of_memory"])
def test_a_load_that_ended_early_is_not_shown_as_loaded(client, fake_read_model, end_reason):
    fake_read_model.add_run(finished_run(last_execution=report(end_reason=end_reason)))

    page = client.get("/runs/run-7")

    assert "The code did not load." in page.text
    assert f"The execution ended early: {end_reason}." in page.text
    assert "The code loaded in the sandbox." not in page.text


def test_the_report_of_an_older_revision_is_not_shown_as_the_latest(client, fake_read_model):
    run = finished_run(revisions=[CODE, "this is not python("])
    newer = {"type": "revision_created", "time": "2026-12-04T09:31:00Z", "payload": {}}
    fake_read_model.add_run(finished_run(revisions=run.revisions, events=[*run.events, newer]))

    page = client.get("/runs/run-7")

    assert "The latest revision has not been loaded in the sandbox yet." in page.text
    assert "The code loaded in the sandbox." not in page.text


def test_the_run_page_of_a_run_without_code_yet(client, fake_read_model) -> None:
    fake_read_model.add_run(
        finished_run(
            state="failed",
            revisions=[],
            last_execution=None,
            # What the real read model returns for a run without a revision.
            provenance={"model_id": None, "prompt_version": None, "tokens": {"single": 900}},
            events=[],
        )
    )

    page = client.get("/runs/run-7")

    assert page.status_code == 200
    assert "No code revision yet." in page.text
    assert "No provenance recorded yet." in page.text
    assert "None" not in page.text
    assert "has not been loaded in the sandbox yet" in page.text


def test_the_run_page_shows_the_latest_of_several_revisions(client, fake_read_model) -> None:
    fake_read_model.add_run(finished_run(revisions=["def old(): pass\n", CODE]))

    page = client.get("/runs/run-7")

    assert "Revision 2 of 2" in page.text
    assert "def add(a, b):" in page.text
    assert "def old()" not in page.text


def test_generated_code_is_shown_as_text_not_as_html(client, fake_read_model) -> None:
    code = 'def f():\n    return "<script>alert(1)</script>"\n'
    fake_read_model.add_run(finished_run(revisions=[code], task_title="<b>bold</b>"))

    page = client.get("/runs/run-7")

    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;" in page.text
    assert "<b>bold</b>" not in page.text


def test_an_unknown_run_gives_a_404_page(client) -> None:
    page = client.get("/runs/no-such-run")

    assert page.status_code == 404
    assert "There is no run with the id no-such-run." in page.text


# --- with the real engine, the scripted LLM and the fake sandbox ---


class StubAuthor:
    """Stand-in for the single agent: no template exists before B-09, so the task is the prompt."""

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Ask the model once and parse its answer."""
        request = LLMRequest(
            role="single",
            call_kind="code",
            prompt_version="test-stub",
            parts=[RequestPart(origin="task_field", text=task.text)],
            output_schema=CodeRevision.model_json_schema(),
        )
        response = call_model(request)
        try:
            return CodeRevision.model_validate_json(response.text)
        except ValidationError as error:
            raise MalformedOutputError(str(error)) from error


@pytest.mark.usefixtures("run_process")
def test_the_form_drives_a_real_run_with_the_scripted_llm(tmp_path: Path, monkeypatch):
    step = SessionStep(
        role="single",
        call_kind="code",
        text=CodeRevision(code=CODE).model_dump_json(),
        usage=TokenUsage(input_tokens=300, output_tokens=100),
        stop="end",
    )
    llm = ScriptedLLM(Session(steps=[step]))
    sandbox = FakeSandbox([report()])
    database = tmp_path / "devteam.db"
    install_engine(
        Engine(
            database=database,
            client=llm,
            call_parameters={"provider": "scripted", "model": "scripted-llm", "effort": "medium"},
            token_cap=30_000,
            sandbox=sandbox,
            sandbox_limits=SandboxLimits(timeout_s=5),
            code_author=StubAuthor(),
        )
    )
    monkeypatch.setattr(queries, "_database", database)
    client = browser(real_backend())

    response = client.post("/runs", data=VALID_FORM, follow_redirects=False)

    assert response.status_code == 303
    run_id = response.headers["location"].removeprefix("/runs/")
    with closing(connect(database)) as conn:
        events = [read_event(event) for event in EventLog(conn).read_run(run_id)]
    kinds = [type(event) for event in events]
    assert kinds[0] is TaskSubmitted
    assert RevisionCreated in kinds
    assert LoadChecked in kinds
    assert len(llm.calls) == 1
    # The held-back checks never reach the model.
    assert "assert add(-1, 1) == 0" not in str(llm.calls[0])
    # The pages show the run as the real read model reads it.
    assert f'href="/runs/{run_id}"' in client.get("/").text
    page = client.get(f"/runs/{run_id}").text
    assert "ready_for_review" in page
    assert "def add(a, b):" in page
    assert "test-stub" in page
    assert "single: 400" in page
    assert "The code loaded in the sandbox." in page


# --- devteam serve ---


@pytest.fixture
def served(monkeypatch, tmp_path: Path) -> dict:
    """Let `serve_command` run without a server, a `.env` file or the real state folder.

    Returns what the command would have served: the app, the host and the port.
    """
    started: dict = {}
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("DEVTEAM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(
        "uvicorn.run", lambda app, host, port: started.update(app=app, host=host, port=port)
    )
    monkeypatch.setattr(engine_module, "_installed", None)
    monkeypatch.setattr(queries, "_database", None)
    return started


def test_serve_shows_the_run_list_even_when_the_engine_cannot_be_built(served, monkeypatch):
    def build_engine(settings):
        raise TemplateError("the prompt templates arrive after B-09")

    monkeypatch.setattr("devteam.orchestrator.launch.build_engine", build_engine)

    exit_code = app_module.serve_command("127.0.0.1", 8123)

    assert exit_code == 0
    assert (served["host"], served["port"]) == ("127.0.0.1", 8123)
    assert engine_module._installed is None
    client = TestClient(served["app"], base_url="http://127.0.0.1:8123")
    home = client.get("/")
    assert home.status_code == 200
    assert "the prompt templates arrive after B-09" in home.text
    assert "No runs yet." in home.text  # from the real read model
    assert client.get("/runs/no-such-run").status_code == 404


def test_serve_installs_the_engine_and_the_database_of_the_settings(
    served, monkeypatch, tmp_path: Path
) -> None:
    built = object()
    monkeypatch.setattr("devteam.orchestrator.launch.build_engine", lambda settings: built)

    assert app_module.serve_command() == 0

    assert engine_module._installed is built
    assert queries._database == tmp_path / "state" / "devteam.db"


def test_serve_explains_an_invalid_setting(served, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DEVTEAM_TOKEN_CAP_PER_RUN", "30k")

    assert app_module.serve_command() == 1

    message = capsys.readouterr().err
    assert message.startswith("devteam serve: invalid settings: DEVTEAM_TOKEN_CAP_PER_RUN: ")
    assert "30k" not in message
    assert served == {}


def test_serve_explains_an_unreadable_settings_file(served, monkeypatch, capsys, tmp_path: Path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("DEVTEAM_EFFORT=low", encoding="utf-16")  # as Windows PowerShell does
    monkeypatch.setitem(Settings.model_config, "env_file", dotenv)

    assert app_module.serve_command() == 1

    assert capsys.readouterr().err.startswith("devteam serve: cannot read the settings: ")
    assert served == {}
