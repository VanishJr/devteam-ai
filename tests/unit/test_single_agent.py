"""The single agent (backlog B-16): one code call, at most one repair call, then the result.

The agent gets stub templates made of placeholders only, so that no test depends on the
wording of the real ones. Most tests hand it a scripted `ModelCall`; the last ones run it
inside the engine with the scripted LLM and the fake sandbox, to see what the call log keeps.
"""

from contextlib import closing
from pathlib import Path

import pytest

from devteam.agents.single import OUTPUT_SCHEMA, SingleAgent
from devteam.agents.templates import PromptTemplates, output_schema
from devteam.domain.events import read_event
from devteam.domain.models import (
    CodeRevision,
    ExecutionReport,
    FunctionSignature,
    PublicTask,
    TaskView,
)
from devteam.llm.budget import BudgetExhaustedError
from devteam.llm.call_log import read_calls
from devteam.llm.client import LLMRequest, LLMResponse, RequestPart, TokenUsage
from devteam.llm.fake import ScriptedLLM, Session, SessionStep
from devteam.llm.gateway import ProviderError
from devteam.orchestrator.engine import Engine
from devteam.orchestrator.roles import MalformedOutputError
from devteam.sandbox.base import SandboxLimits
from devteam.sandbox.fake import FakeSandbox
from devteam.storage.db import connect
from devteam.storage.event_log import EventLog

STUB = PromptTemplates(
    version="test-stub",
    texts={"code": "${task}${signature}", "repair": "${task}${output}${problems}"},
)
CODE = "def add(a, b):\n    return a + b\n"
VALID = CodeRevision(code=CODE).model_dump_json()
NOT_JSON = "Here is the code: def add(a, b): return a + b"
TASK = TaskView(
    text="Write a function that adds two numbers.",
    signature=FunctionSignature(name="add", parameters=["a", "b"]),
)
USAGE = TokenUsage(input_tokens=300, output_tokens=100)


def answer(text: str, stop: str = "end") -> LLMResponse:
    """A model response with `text`."""
    return LLMResponse(text=text, usage=USAGE, model_id="scripted-llm", stop=stop)


class ScriptedCalls:
    """A `ModelCall` that returns or raises the scripted outcomes in order."""

    def __init__(self, *outcomes: LLMResponse | Exception) -> None:
        """Keep the outcomes; the first call gets the first one."""
        self._outcomes = list(outcomes)
        self.requests: list[LLMRequest] = []

    def __call__(self, request: LLMRequest) -> LLMResponse:
        """Record the request and return or raise the next outcome."""
        self.requests.append(request)
        outcome = self._outcomes[len(self.requests) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def kinds(calls: ScriptedCalls) -> list[str]:
    """The call kinds of the requests, in order."""
    return [request.call_kind for request in calls.requests]


def test_a_valid_answer_is_the_revision_after_one_code_call() -> None:
    calls = ScriptedCalls(answer(VALID))

    revision = SingleAgent(STUB).write_code(TASK, calls)

    assert revision == CodeRevision(code=CODE)
    [request] = calls.requests
    assert (request.role, request.call_kind, request.prompt_version) == (
        "single",
        "code",
        "test-stub",
    )
    # The schema of a CodeRevision without our docstring: only templates speak to the model.
    assert request.output_schema == OUTPUT_SCHEMA == output_schema(CodeRevision)
    assert "description" not in request.output_schema
    assert request.parts == [
        RequestPart(origin="task_field", text=TASK.text),
        RequestPart(origin="task_field", text="def add(a, b):"),
    ]


def test_a_code_template_that_shows_the_plan_leaves_it_out_for_the_single_oneshot_call() -> None:
    # The loop's `code` template shows the plan (B-22). `single-oneshot` has none.
    with_plan = PromptTemplates(
        version="test-stub",
        texts={
            "code": "${task}\nSteps:\n${steps}\nCriteria:\n${criteria}\nEnd",
            "repair": STUB.texts["repair"],
        },
    )
    calls = ScriptedCalls(answer(NOT_JSON), answer(VALID))

    SingleAgent(with_plan).write_code(TASK, calls)

    code_call, repair_call = calls.requests
    assert code_call.parts == [
        RequestPart(origin="task_field", text=TASK.text),
        RequestPart(origin="template", text="\nSteps:\n"),
        RequestPart(origin="template", text="\nCriteria:\n"),
        RequestPart(origin="template", text="\nEnd"),
    ]
    assert repair_call.parts == [
        RequestPart(origin="task_field", text=TASK.text),
        RequestPart(origin="model_output", text=NOT_JSON),
        RequestPart(origin="model_output", text="json_invalid"),
    ]


def test_a_malformed_answer_gets_one_repair_call_and_its_code_comes_from_the_last_call() -> None:
    repaired = CodeRevision(code="def add(a, b):\n    return b + a\n")
    calls = ScriptedCalls(answer(NOT_JSON), answer(repaired.model_dump_json()))

    revision = SingleAgent(STUB).write_code(TASK, calls)

    assert revision == repaired
    assert kinds(calls) == ["code", "repair"]
    repair = calls.requests[1]
    assert (repair.role, repair.prompt_version) == ("single", "test-stub")
    assert repair.output_schema == OUTPUT_SCHEMA
    task_part, output_part, problems_part = repair.parts
    assert task_part == RequestPart(origin="task_field", text=TASK.text)
    assert output_part == RequestPart(origin="model_output", text=NOT_JSON)
    assert problems_part == RequestPart(origin="model_output", text="json_invalid")


@pytest.mark.parametrize(
    ("first", "problems"),
    [
        ("{}", "code: missing"),
        ('{"code": "   "}', "code: value_error"),
        ('{"code": "x", "tests": []}', "tests: extra_forbidden"),
        ('{"code": 1}', "code: string_type"),
    ],
)
def test_the_repair_call_gets_error_types_only_and_no_wording_of_ours(
    first: str, problems: str
) -> None:
    calls = ScriptedCalls(answer(first), answer(VALID))

    SingleAgent(STUB).write_code(TASK, calls)

    assert calls.requests[1].parts[-1] == RequestPart(origin="model_output", text=problems)


@pytest.mark.parametrize("second", [NOT_JSON, '{"code": "   "}', '{"code": "x", "tests": []}'])
def test_an_answer_still_malformed_after_the_repair_call_raises(second: str) -> None:
    calls = ScriptedCalls(answer(NOT_JSON), answer(second))

    with pytest.raises(MalformedOutputError, match="after the repair call"):
        SingleAgent(STUB).write_code(TASK, calls)

    assert kinds(calls) == ["code", "repair"]


def test_a_refusal_gets_no_repair_call_and_never_becomes_a_revision() -> None:
    # Even a refused answer that would validate is not used.
    calls = ScriptedCalls(answer(VALID, stop="refusal"))

    with pytest.raises(MalformedOutputError, match="refused"):
        SingleAgent(STUB).write_code(TASK, calls)

    assert kinds(calls) == ["code"]


def test_a_refused_repair_call_raises() -> None:
    calls = ScriptedCalls(answer(NOT_JSON), answer(VALID, stop="refusal"))

    with pytest.raises(MalformedOutputError, match="refused"):
        SingleAgent(STUB).write_code(TASK, calls)

    assert kinds(calls) == ["code", "repair"]


@pytest.mark.parametrize(
    "error", [BudgetExhaustedError("cap reached"), ProviderError("bad key"), RuntimeError("bug")]
)
@pytest.mark.parametrize("failing_call", [1, 2])
def test_an_error_of_a_model_call_goes_through_unchanged(
    error: Exception, failing_call: int
) -> None:
    outcomes = [error] if failing_call == 1 else [answer(NOT_JSON), error]
    calls = ScriptedCalls(*outcomes)

    with pytest.raises(type(error)) as raised:
        SingleAgent(STUB).write_code(TASK, calls)

    assert raised.value is error
    assert len(calls.requests) == failing_call


# Inside the engine: what the call log and the event log keep.

# A run needs a process with no scoring module loaded (tests/conftest.py).
as_run_process = pytest.mark.usefixtures("run_process")
PUBLIC_TASK = PublicTask(task_id=17, text=TASK.text, signature=TASK.signature)


def run_in_engine(tmp_path: Path, *texts: str) -> tuple[Path, str]:
    """Run `single-oneshot` with the single agent and scripted answers; return the database
    and the run id."""
    usage = TokenUsage(input_tokens=300, output_tokens=100)
    steps = [
        SessionStep(role="single", call_kind=kind, text=text, usage=usage)
        for kind, text in zip(["code", "repair"], texts, strict=False)
    ]
    loaded = ExecutionReport(
        load_error=None, results=[], end_reason="completed", duration_s=0.1, image="fake"
    )
    database = tmp_path / "devteam.db"
    engine = Engine(
        database=database,
        client=ScriptedLLM(Session(steps=steps)),
        call_parameters={"provider": "scripted"},
        token_cap=30_000,
        sandbox=FakeSandbox([loaded]),
        sandbox_limits=SandboxLimits(),
        code_author=SingleAgent(STUB),
    )
    return database, engine.run_public_task(PUBLIC_TASK)


@as_run_process
def test_every_call_is_logged_with_the_template_version_and_the_revision_links_the_last(
    tmp_path: Path,
) -> None:
    database, run_id = run_in_engine(tmp_path, NOT_JSON, VALID)

    with closing(connect(database)) as conn:
        calls = read_calls(conn, run_id)
        events = [read_event(event) for event in EventLog(conn).read_run(run_id)]
    assert [(call.request.call_kind, call.request.prompt_version) for call in calls] == [
        ("code", "test-stub"),
        ("repair", "test-stub"),
    ]
    revision = next(event for event in events if event.event_type == "revision_created")
    assert revision.llm_call_id == calls[-1].call_id
    assert revision.tokens_used == 800  # both calls are counted


@as_run_process
def test_output_still_malformed_after_the_repair_call_ends_the_run_as_failed(
    tmp_path: Path,
) -> None:
    database, run_id = run_in_engine(tmp_path, NOT_JSON, NOT_JSON)

    with closing(connect(database)) as conn:
        events = [read_event(event) for event in EventLog(conn).read_run(run_id)]
        assert len(read_calls(conn, run_id)) == 2
    assert [event.event_type for event in events] == ["task_submitted", "run_failed"]
    assert events[-1].reason == "malformed_output"
