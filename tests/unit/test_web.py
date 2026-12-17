"""Tests of the first dashboard page (backlog B-20).

The pages are driven with FastAPI's test client. Most tests use the fake read model
(tests/conftest.py). One test starts a real run through the form: the real engine with
the scripted LLM and the fake sandbox, so no network, no Docker and no code is run. The
real read model does not exist yet, so the pages read runs from the fake.
"""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from devteam.agents.templates import TemplateError
from devteam.domain.events import LoadChecked, RevisionCreated, TaskSubmitted, read_event
from devteam.domain.models import CodeRevision, ExecutionReport, TaskView
from devteam.llm.client import LLMRequest, RequestPart, TokenUsage
from devteam.llm.fake import ScriptedLLM, Session, SessionStep
from devteam.orchestrator import engine as engine_module
from devteam.orchestrator.engine import Engine, RunInterruptedError, install_engine
from devteam.orchestrator.roles import MalformedOutputError, ModelCall
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.fake import FakeSandbox
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog
from devteam.storage.queries import RunDetail
from devteam.web import app as app_module
from devteam.web.app import Backend, create_app

CODE = "def add(a, b):\n    return a + b\n"
STARTED_AT = datetime(2026, 12, 4, 9, 30, tzinfo=UTC)
VALID_FORM = {
    "specification": "Write add(a, b) that returns the sum of two numbers.",
    "function_name": "add",
    "parameters": "a, b",
    "visible_examples": "add(1, 2) == 3\n",
    "held_back_checks": "assert add(-1, 1) == 0\n\nassert add(0, 0) == 0",
}


def report(load_error: str | None = None) -> ExecutionReport:
    """An execution report of a load with no test."""
    return ExecutionReport(
        load_error=load_error, results=[], end_reason="completed", duration_s=0.12, image="fake"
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


@pytest.fixture
def client(fake_read_model) -> TestClient:
    """A test client of the dashboard on the empty fake read model."""
    return TestClient(create_app(fake_backend(fake_read_model)))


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


def test_the_home_page_still_works_without_the_real_read_model(fake_read_model) -> None:
    def list_runs() -> list:
        raise NotImplementedError("list_runs arrives with backlog item B-11")

    backend = Backend(fake_read_model.start_run, list_runs, fake_read_model.get_run)

    page = TestClient(create_app(backend)).get("/")

    assert page.status_code == 200
    assert "The run list is not available yet" in page.text
    assert "<form" in page.text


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

    TestClient(create_app(backend)).post("/runs", data=VALID_FORM, follow_redirects=False)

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
    # The page must not have checks of its own: what TaskSpec rejects, the form rejects.
    from devteam.domain.models import TaskSpec

    with pytest.raises(ValidationError):
        TaskSpec(specification="   ")
    assert client.post("/runs", data={"specification": "   "}).status_code == 422


def test_no_run_starts_when_the_engine_is_not_available(fake_read_model) -> None:
    backend = fake_backend(fake_read_model, start_unavailable="Runs cannot start: no templates")
    client = TestClient(create_app(backend))

    home = client.get("/")
    response = client.post("/runs", data=VALID_FORM)

    assert "Runs cannot start: no templates" in home.text
    assert response.status_code == 503
    assert fake_read_model.list_runs() == []


def test_form_errors_show_even_when_the_engine_is_not_available(fake_read_model) -> None:
    backend = fake_backend(fake_read_model, start_unavailable="Runs cannot start: no templates")

    response = TestClient(create_app(backend)).post("/runs", data={"specification": "  "})

    assert response.status_code == 422
    assert "Specification:" in response.text


def test_an_interrupted_run_is_reported_on_the_form(fake_read_model) -> None:
    def start_run(spec, variant):
        try:
            raise ConnectionError("provider unreachable")
        except ConnectionError as cause:
            raise RunInterruptedError("run-9") from cause

    backend = Backend(start_run, fake_read_model.list_runs, fake_read_model.get_run)

    response = TestClient(create_app(backend)).post("/runs", data=VALID_FORM)

    assert response.status_code == 502
    assert "run-9" in response.text
    assert "provider unreachable" in response.text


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


def test_the_run_page_of_a_run_without_code_yet(client, fake_read_model) -> None:
    fake_read_model.add_run(
        finished_run(state="coding", revisions=[], last_execution=None, provenance={}, events=[])
    )

    page = client.get("/runs/run-7")

    assert page.status_code == 200
    assert "No code revision yet." in page.text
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
def test_the_form_drives_a_real_run_with_the_scripted_llm(tmp_path: Path, fake_read_model):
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
    backend = Backend(engine_module.start_run, fake_read_model.list_runs, fake_read_model.get_run)

    response = TestClient(create_app(backend)).post(
        "/runs", data=VALID_FORM, follow_redirects=False
    )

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


# --- devteam serve ---


def test_serve_starts_even_when_the_engine_cannot_be_built(monkeypatch) -> None:
    started = {}

    def build_engine(settings):
        raise TemplateError("the prompt templates arrive after B-09")

    def run(app, host, port):
        started.update(backend=app.state.backend, host=host, port=port)

    monkeypatch.setattr("devteam.orchestrator.launch.build_engine", build_engine)
    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.setattr(engine_module, "_installed", None)

    exit_code = app_module.serve_command("127.0.0.1", 8123)

    assert exit_code == 0
    assert started["host"] == "127.0.0.1"
    assert started["port"] == 8123
    assert "the prompt templates arrive after B-09" in started["backend"].start_unavailable
    assert engine_module._installed is None


def test_serve_installs_the_engine_it_built(monkeypatch) -> None:
    built = object()
    monkeypatch.setattr("devteam.orchestrator.launch.build_engine", lambda settings: built)
    monkeypatch.setattr("uvicorn.run", lambda app, host, port: None)
    monkeypatch.setattr(engine_module, "_installed", None)

    app_module.serve_command()

    assert engine_module._installed is built
