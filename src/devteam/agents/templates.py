"""Prompt templates: where they are, how they are loaded, and how a request is built from one.

The templates are the files in `prompts/`: a `VERSION` file and one `<kind>.txt` per kind
of call. If a file that every variant needs is missing, or any file is not valid,
`load_templates` raises `TemplateError`, so no run can start. The version is sent with
every call as `prompt_version`, and the call log stores it (requirement N6).
`prompts/README.md` describes the files and placeholders of `code` and `repair`; what
the loop adds is described here until that file is updated with the templates (B-23).

Every variant needs the kinds `code` and `repair` (`BASE_KINDS`). The loop needs four
more: `plan`, `tests`, `change_request` and `revise` (`LOOP_KINDS`). With `code` they are
the five calls of docs/protocol.md, section 3. The four are there together or not at
all. Without them the templates still load and `single-oneshot` runs; `has_loop_kinds`
says whether they are there. Some of the four without the others is an error for every
variant, `single-oneshot` too: a half-written set must not go unnoticed.

One template serves every variant. `PLACEHOLDERS` lists what each kind may use: all that
its call may see in some variant (the table "What each call can see" of the protocol).
Where a variant may not see a value, the role passes an empty part, and empty parts are
left out. A template of `single-oneshot` may use the plan placeholders too: there they
are always empty.

The placeholders the loop adds. Every value is stored text or JSON made from stored data.
Building a value adds no wording: what to do with it is said by the templates alone.

| Placeholder            | Value                                               | Origin           |
|------------------------|-----------------------------------------------------|------------------|
| `${steps}`             | the plan's steps, a JSON list                       | `model_output`   |
| `${criteria}`          | the plan's acceptance criteria, a JSON list         | `model_output`   |
| `${code}`              | the latest revision, as it is stored                | `model_output`   |
| `${earlier_revisions}` | the code of the revisions before it, a JSON list    | `model_output`   |
| `${tests}`             | the test suite, as JSON                             | `model_output`   |
| `${reports}`           | the execution reports as a prompt shows them        | `sandbox_output` |
|                        | (`devteam.domain.views`), a JSON list, oldest first |                  |
| `${change_requests}`   | the change requests, a JSON list, oldest first      | `model_output`   |

`plan_values` builds the first two; the roles of the loop build the others.

A template is plain text with placeholders written `${name}`. Building a request cuts the
template at its placeholders, in one pass: the text between them becomes parts with
origin `template`, and each placeholder becomes one part with the origin of its value.
The leak audit relies on these origins (docs/protocol.md, section 9). A value is never
searched for placeholders, so `${output}` inside a task text stays plain text. Every
template must use `${task}`, since every call is a fresh prompt; a placeholder that its
kind does not have (`PLACEHOLDERS`) is an error when the templates are loaded.

The model also sees the output schema of a call. `output_schema` drops its titles and
descriptions, which pydantic fills from our class names and docstrings: only the
templates, under their version, speak to the model.

Requirements (docs/requirements.md): N6.
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from devteam.domain.models import TaskView
from devteam.llm.client import RequestPart

PROMPTS_DIR = Path(__file__).parent / "prompts"

TASK_PLACEHOLDERS = ("task", "signature", "examples")
PLAN_PLACEHOLDERS = ("steps", "criteria")
# The kinds every variant needs, and the kinds the loop needs on top.
BASE_KINDS = ("code", "repair")
LOOP_KINDS = ("plan", "tests", "change_request", "revise")
# The kinds of template, each with the placeholders it may use.
PLACEHOLDERS: Mapping[str, tuple[str, ...]] = {
    "code": (*TASK_PLACEHOLDERS, *PLAN_PLACEHOLDERS),
    "repair": (*TASK_PLACEHOLDERS, "output", "problems"),
    "plan": TASK_PLACEHOLDERS,
    "tests": (*TASK_PLACEHOLDERS, *PLAN_PLACEHOLDERS, "code"),
    "change_request": (
        *TASK_PLACEHOLDERS,
        *PLAN_PLACEHOLDERS,
        "tests",
        "code",
        "earlier_revisions",
        "reports",
        "change_requests",
    ),
    "revise": (
        *TASK_PLACEHOLDERS,
        *PLAN_PLACEHOLDERS,
        "tests",
        "code",
        "reports",
        "change_requests",
    ),
}

_PLACEHOLDER = re.compile(r"\$\{(\w+)\}")


class TemplateError(RuntimeError):
    """The prompt templates are missing or not valid, so no run can start."""


@dataclass(frozen=True)
class PromptTemplates:
    """One version of the templates: the text of every kind of call."""

    version: str
    texts: Mapping[str, str]  # kind -> template text

    def __post_init__(self) -> None:
        """Check the version and that every kind has a template with known placeholders.

        The kinds of the loop are checked only if one of them is there; then all four
        must be.
        """
        # A copy of our own: a text put into the caller's mapping later is never checked.
        object.__setattr__(self, "texts", dict(self.texts))
        if not self.version.strip():
            raise TemplateError("the prompt version is empty")
        unknown_kinds = sorted(set(self.texts) - set(PLACEHOLDERS))
        if unknown_kinds:
            raise TemplateError(
                f"unknown kinds of prompt template {unknown_kinds}; "
                f"the kinds are {list(PLACEHOLDERS)}"
            )
        loop_kinds = [kind for kind in LOOP_KINDS if kind in self.texts]
        if loop_kinds and not self.has_loop_kinds:
            missing = [kind for kind in LOOP_KINDS if kind not in self.texts]
            raise TemplateError(
                f"the prompt templates of the loop come together or not at all: "
                f"{loop_kinds} are there but {missing} are missing"
            )
        for kind in (*BASE_KINDS, *loop_kinds):
            allowed = PLACEHOLDERS[kind]
            text = self.texts.get(kind)
            if text is None or not text.strip():
                raise TemplateError(f"the prompt template {kind!r} is missing or empty")
            found = _PLACEHOLDER.findall(text)
            if text.count("${") != len(found):  # such as `${ task }`, sent as plain text
                raise TemplateError(
                    f"the prompt template {kind!r} has a `${{` that is no placeholder"
                )
            unknown = sorted(set(found) - set(allowed))
            if unknown:
                raise TemplateError(
                    f"the prompt template {kind!r} uses unknown placeholders {unknown}; "
                    f"it may use {list(allowed)}"
                )
            if "task" not in found:
                raise TemplateError(f"the prompt template {kind!r} never uses ${{task}}")

    @property
    def has_loop_kinds(self) -> bool:
        """Say whether the loop's four templates are there; an iterative variant needs them."""
        return all(kind in self.texts for kind in LOOP_KINDS)

    def parts(self, kind: str, values: Mapping[str, RequestPart]) -> list[RequestPart]:
        """Build the parts of one request from the template `kind`, in one pass.

        `values` holds one part for every placeholder of the kind and no other, whether
        the template uses the placeholder or not: a role that forgets a value fails with
        every template, not only with one that shows the value. Empty parts are left out.
        """
        text = self.texts.get(kind)
        if text is None:
            raise TemplateError(f"there is no prompt template {kind!r}")
        if set(values) != set(PLACEHOLDERS[kind]):
            raise ValueError(
                f"the template {kind!r} needs a value for each of {list(PLACEHOLDERS[kind])} "
                f"and no other, but got {sorted(values)}"
            )
        parts = []
        start = 0
        for match in _PLACEHOLDER.finditer(text):
            parts.append(RequestPart(origin="template", text=text[start : match.start()]))
            parts.append(values[match.group(1)])
            start = match.end()
        parts.append(RequestPart(origin="template", text=text[start:]))
        return [part for part in parts if part.text]


def task_values(task: TaskView) -> dict[str, RequestPart]:
    """Return the values of the task placeholders: what agents may see of the task."""
    signature = ""
    if task.signature is not None:
        signature = f"def {task.signature.name}({', '.join(task.signature.parameters)}):"
    return {
        "task": RequestPart(origin="task_field", text=task.text),
        "signature": RequestPart(origin="task_field", text=signature),
        "examples": RequestPart(origin="task_field", text="\n".join(task.visible_examples)),
    }


def plan_values(steps: Sequence[str] = (), criteria: Sequence[str] = ()) -> dict[str, RequestPart]:
    """Return the values of the plan placeholders, each a JSON list of the model's texts.

    A call that may not see the steps, the criteria or either leaves them out; without a
    plan call both are empty. An empty list gives an empty part, which is left out.
    """
    return {
        "steps": RequestPart(origin="model_output", text=_json_list(steps)),
        "criteria": RequestPart(origin="model_output", text=_json_list(criteria)),
    }


def _json_list(items: Sequence[Any]) -> str:
    """Return `items` as one line of JSON, or no text for no items."""
    if isinstance(items, str):  # a text is a sequence of its characters
        raise TypeError("a list of texts is needed, not one text")
    return json.dumps(list(items), ensure_ascii=False) if items else ""


def output_schema(handoff: type[BaseModel]) -> dict[str, Any]:
    """Return the JSON schema of `handoff` without a title or description at any level."""
    return _without_prose(handoff.model_json_schema())


def _without_prose(schema: Any) -> Any:
    """Drop "title" and "description" from every schema object; property names stay."""
    if isinstance(schema, list):
        return [_without_prose(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    kept = {}
    for key, value in schema.items():
        if key in ("title", "description"):
            continue
        if key in ("properties", "$defs"):  # a name -> schema map: a field may be "title"
            kept[key] = {name: _without_prose(item) for name, item in value.items()}
        else:
            kept[key] = _without_prose(value)
    return kept


def load_templates() -> PromptTemplates:
    """Read the version and the templates from `PROMPTS_DIR`.

    Raises `TemplateError` if the version file or a template is missing or not valid. A
    file of the loop's kinds may be missing as long as all four are.
    """
    try:
        version = (PROMPTS_DIR / "VERSION").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise TemplateError(
            f"the prompt version file VERSION is missing in {PROMPTS_DIR}"
        ) from None
    except UnicodeDecodeError:
        raise TemplateError(
            f"the prompt version file VERSION in {PROMPTS_DIR} is not UTF-8 text"
        ) from None
    texts = {}
    for kind in (*BASE_KINDS, *LOOP_KINDS):
        path = PROMPTS_DIR / f"{kind}.txt"
        try:
            texts[kind] = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if kind in LOOP_KINDS:
                continue  # `PromptTemplates` refuses some of the loop's kinds without the rest
            raise TemplateError(
                f"the prompt template {path.name} is missing in {PROMPTS_DIR}"
            ) from None
        except UnicodeDecodeError:
            raise TemplateError(
                f"the prompt template {path.name} in {PROMPTS_DIR} is not UTF-8 text"
            ) from None
    return PromptTemplates(version=version, texts=texts)
