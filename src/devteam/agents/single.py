"""Single-agent role used by the variants `single-oneshot` and `single-iter`.

One agent with everything in view: it writes the code, its own tests and its own change
requests. It uses the same prompt templates and the same token cap as the team roles
(docs/protocol.md, section 3). In v0.1 it writes the first revision only, for
`single-oneshot`; the loop of `single-iter` arrives with B-22.

`SingleAgent` implements `CodeAuthor` (`devteam.orchestrator.roles`). It gets its
templates when it is built and calls the model only through the `ModelCall` the engine
hands it: one code call, and if the answer is not valid, one repair call with the answer
and why it failed. A valid answer is the revision, so the code always comes from the last
call; a second invalid answer raises `MalformedOutputError`. `BudgetExhaustedError` and
every other error of a model call go through unchanged.

Valid means: the answer is not a refusal and its text validates as a `CodeRevision`. A
cut-off answer is cut in its text too, so it fails validation. Whether the code parses is
not checked: the engine's load check records that, and a check here would turn the repair
call into feedback, which `single-oneshot` does not have.

A refusal gets no repair call: the repair call fixes the form of an answer, and the same
request would most likely be refused again, at the cost of the run's budget. The text of
a refused answer never becomes a revision. The call log keeps `stop = "refusal"`, so the
malformed rate can leave refusals out; protocol section 10 counts a refusal as a result.

Requirements (docs/requirements.md): F12, E2, N6.
"""

from pydantic import ValidationError

from devteam.agents.templates import PromptTemplates, output_schema, plan_values, task_values
from devteam.domain.models import CodeRevision, TaskView
from devteam.llm.client import LLMRequest, LLMResponse, RequestPart
from devteam.orchestrator.roles import MalformedOutputError, ModelCall

# The JSON schema of the answer, sent with the code call and the repair call.
OUTPUT_SCHEMA = output_schema(CodeRevision)


class SingleAgent:
    """Implements `CodeAuthor`: one code call and at most one repair call."""

    def __init__(self, templates: PromptTemplates) -> None:
        """Use `templates` for every call; their version is sent with each one."""
        self._templates = templates

    def write_code(self, task: TaskView, call_model: ModelCall) -> CodeRevision:
        """Write the first revision for `task`, calling the model only through `call_model`.

        Raises `MalformedOutputError` after a refusal, or when the answer still fails
        validation after the repair call.
        """
        task_parts = task_values(task)
        # `single-oneshot` has no plan call, so the plan placeholders stay empty.
        response = call_model(self._request("code", {**task_parts, **plan_values()}))
        try:
            return _revision(response)
        except ValidationError as error:
            problems = _describe(error)
        repair_values = {
            **task_parts,
            "output": RequestPart(origin="model_output", text=response.text),
            "problems": RequestPart(origin="model_output", text=problems),
        }
        response = call_model(self._request("repair", repair_values))
        try:
            return _revision(response)
        except ValidationError as error:
            raise MalformedOutputError(
                f"the answer still fails validation after the repair call: {_describe(error)}"
            ) from error

    def _request(self, kind: str, values: dict[str, RequestPart]) -> LLMRequest:
        """Build the request of the call `kind` ("code" or "repair") from its template."""
        return LLMRequest(
            role="single",
            call_kind=kind,
            prompt_version=self._templates.version,
            parts=self._templates.parts(kind, values),
            output_schema=OUTPUT_SCHEMA,
        )


def _revision(response: LLMResponse) -> CodeRevision:
    """Return the revision in `response`; `MalformedOutputError` for a refusal, which gets
    no repair call, and `ValidationError` for text that is not a valid `CodeRevision`."""
    if response.stop == "refusal":
        raise MalformedOutputError("the model refused; a refusal gets no repair call")
    return CodeRevision.model_validate_json(response.text)


def _describe(error: ValidationError) -> str:
    """List why the text failed validation, one `field: error type` per line: pydantic's
    error types only, no message, so the repair template owns every word the model reads."""
    lines = []
    for problem in error.errors(include_url=False, include_input=False, include_context=False):
        place = ".".join(str(item) for item in problem["loc"])
        lines.append(f"{place}: {problem['type']}" if place else problem["type"])
    return "\n".join(lines)
