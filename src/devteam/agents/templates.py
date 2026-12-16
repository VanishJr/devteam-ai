"""Prompt templates: where they are, how they are loaded, and how a request is built from one.

No template exists before the task lists are frozen (backlog B-09). Until then
`load_templates` raises `TemplateError`, so no run can start. Adding the templates needs
no code change: `prompts/README.md` lists the files (a `VERSION` and one template per
kind of call) and the placeholders with their values and origins. The version is sent
with every call as `prompt_version`, and the call log stores it (requirement N6).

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

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from devteam.domain.models import TaskView
from devteam.llm.client import RequestPart

PROMPTS_DIR = Path(__file__).parent / "prompts"

TASK_PLACEHOLDERS = ("task", "signature", "examples")
# The kinds of template, each with the placeholders it may use. B-22 adds the team's kinds.
PLACEHOLDERS: Mapping[str, tuple[str, ...]] = {
    "code": TASK_PLACEHOLDERS,
    "repair": (*TASK_PLACEHOLDERS, "output", "problems"),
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
        """Check the version and that every kind has a template with known placeholders."""
        if not self.version.strip():
            raise TemplateError("the prompt version is empty")
        for kind, allowed in PLACEHOLDERS.items():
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

    def parts(self, kind: str, values: Mapping[str, RequestPart]) -> list[RequestPart]:
        """Build the parts of one request from the template `kind`, in one pass.

        `values` holds a part for every placeholder of the kind. Empty parts are left out.
        """
        text = self.texts[kind]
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

    Raises `TemplateError` if there is no version file yet, which is the case until the
    templates are written after B-09, or if a template is missing or not valid.
    """
    try:
        version = (PROMPTS_DIR / "VERSION").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise TemplateError(
            f"there are no prompt templates in {PROMPTS_DIR} yet: they are written only "
            "after the task lists are frozen (backlog B-09)"
        ) from None
    texts = {}
    for kind in PLACEHOLDERS:
        path = PROMPTS_DIR / f"{kind}.txt"
        try:
            texts[kind] = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise TemplateError(
                f"the prompt template {path.name} is missing in {PROMPTS_DIR}"
            ) from None
    return PromptTemplates(version=version, texts=texts)
