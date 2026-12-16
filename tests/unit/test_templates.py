"""Prompt templates (backlog B-16): loading, checks, and building the parts of a request.

No template may exist before B-09. The templates here are stubs made of placeholders only:
they hold no instruction for a model.
"""

import json
from pathlib import Path

import pytest

from devteam.agents import templates as templates_module
from devteam.agents.templates import (
    PromptTemplates,
    TemplateError,
    load_templates,
    output_schema,
    task_values,
)
from devteam.domain.models import CodeRevision, FrozenModel, FunctionSignature, TaskView, TestSuite
from devteam.llm.client import RequestPart

STUB_TEXTS = {"code": "${task}\n${signature}\n${examples}", "repair": "${task}${output}${problems}"}
TASK = TaskView(
    text="Write a function that adds two numbers.",
    signature=FunctionSignature(name="add", parameters=["a", "b=0"]),
    visible_examples=["add(1, 2) == 3", "add(1) == 1"],
)


def write_prompts(folder: Path, version: str | None = "test-stub", **texts: str) -> None:
    """Write a version file and template files into `folder`."""
    folder.mkdir(parents=True, exist_ok=True)
    if version is not None:
        (folder / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    for kind, text in texts.items():
        (folder / f"{kind}.txt").write_text(text, encoding="utf-8")


@pytest.fixture
def prompts_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the loader at an empty folder of the test."""
    folder = tmp_path / "prompts"
    folder.mkdir()
    monkeypatch.setattr(templates_module, "PROMPTS_DIR", folder)
    return folder


def test_without_a_version_file_there_are_no_templates_until_b09(prompts_dir: Path) -> None:
    with pytest.raises(TemplateError, match=r"no prompt templates .* \(backlog B-09\)"):
        load_templates()


def test_the_templates_and_their_version_are_read_from_the_prompts_folder(
    prompts_dir: Path,
) -> None:
    write_prompts(prompts_dir, **STUB_TEXTS)

    loaded = load_templates()

    assert loaded == PromptTemplates(version="test-stub", texts=STUB_TEXTS)


def test_a_missing_template_file_is_named(prompts_dir: Path) -> None:
    write_prompts(prompts_dir, code=STUB_TEXTS["code"])

    with pytest.raises(TemplateError, match="repair.txt is missing"):
        load_templates()


@pytest.mark.parametrize(
    ("version", "texts", "problem"),
    [
        ("  ", STUB_TEXTS, "version is empty"),
        ("v1", {**STUB_TEXTS, "code": " \n"}, "'code' is missing or empty"),
        ("v1", {**STUB_TEXTS, "code": "${task}${output}"}, r"unknown placeholders \['output'\]"),
        ("v1", {**STUB_TEXTS, "repair": "${task}${taks}"}, r"unknown placeholders \['taks'\]"),
        ("v1", {**STUB_TEXTS, "code": "{task}"}, r"'code' never uses \$\{task\}"),
        ("v1", {**STUB_TEXTS, "repair": "${output}${problems}"}, r"'repair' never uses"),
        ("v1", {**STUB_TEXTS, "repair": "${task}${ output }"}, r"'repair' has a `\$\{` that"),
        ("v1", {**STUB_TEXTS, "code": "${task}${signature"}, r"'code' has a `\$\{` that"),
    ],
)
def test_templates_that_are_not_valid_are_refused(
    version: str, texts: dict[str, str], problem: str
) -> None:
    with pytest.raises(TemplateError, match=problem):
        PromptTemplates(version=version, texts=texts)


def test_each_placeholder_becomes_a_part_with_the_origin_of_its_value() -> None:
    templates = PromptTemplates(version="v1", texts=STUB_TEXTS)

    parts = templates.parts("code", task_values(TASK))

    assert parts == [
        RequestPart(origin="task_field", text=TASK.text),
        RequestPart(origin="template", text="\n"),
        RequestPart(origin="task_field", text="def add(a, b=0):"),
        RequestPart(origin="template", text="\n"),
        RequestPart(origin="task_field", text="add(1, 2) == 3\nadd(1) == 1"),
    ]


def test_a_task_without_signature_or_examples_leaves_their_parts_out() -> None:
    templates = PromptTemplates(version="v1", texts=STUB_TEXTS)
    task = TaskView(text="Write a function.", signature=None)

    parts = templates.parts("code", task_values(task))

    assert [part.text for part in parts] == ["Write a function.", "\n", "\n"]


def test_values_are_filled_in_one_pass_so_a_placeholder_in_a_value_stays_text() -> None:
    templates = PromptTemplates(version="v1", texts=STUB_TEXTS)
    task = TaskView(text="Print ${output} and ${signature} literally.", signature=None)
    values = {
        **task_values(task),
        "output": RequestPart(origin="model_output", text="not json"),
        "problems": RequestPart(origin="model_output", text="json_invalid"),
    }

    parts = templates.parts("repair", values)

    assert parts == [
        RequestPart(origin="task_field", text="Print ${output} and ${signature} literally."),
        RequestPart(origin="model_output", text="not json"),
        RequestPart(origin="model_output", text="json_invalid"),
    ]


# The output schema: the model sees it, so it carries no prose of ours.


def test_the_output_schema_keeps_the_structure_and_drops_titles_and_descriptions() -> None:
    assert output_schema(CodeRevision) == {
        "additionalProperties": False,
        "properties": {"code": {"type": "string"}},
        "required": ["code"],
        "type": "object",
    }


def test_no_docstring_of_a_nested_handoff_reaches_the_schema() -> None:
    text = json.dumps(output_schema(TestSuite))

    assert '"title"' not in text and '"description"' not in text
    assert "sandbox" not in text  # from the docstring of TestCase
    assert set(output_schema(TestSuite)["$defs"]["TestCase"]["properties"]) == {
        "test_id",
        "source",
        "expect_final_line",
    }


class Note(FrozenModel):
    """A handoff whose fields are named like the keys that are dropped."""

    title: str
    description: str


def test_fields_named_title_or_description_are_kept() -> None:
    assert output_schema(Note)["properties"] == {
        "title": {"type": "string"},
        "description": {"type": "string"},
    }
    assert output_schema(Note)["required"] == ["title", "description"]
