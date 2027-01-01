"""Prompt templates (backlog B-16): loading, checks, and building the parts of a request.

The templates here are stubs made of placeholders only, so that no test depends on the
wording of the real ones; `test_prompt_files.py` checks those.
"""

import copy
import json
from pathlib import Path

import pytest

from devteam.agents import templates as templates_module
from devteam.agents.templates import (
    BASE_KINDS,
    LOOP_KINDS,
    PLACEHOLDERS,
    PromptTemplates,
    TemplateError,
    load_templates,
    output_schema,
    plan_values,
    task_values,
)
from devteam.domain.models import CodeRevision, FrozenModel, FunctionSignature, TaskView, TestSuite
from devteam.llm.client import RequestPart

STUB_TEXTS = {"code": "${task}\n${signature}\n${examples}", "repair": "${task}${output}${problems}"}
# Stubs of the loop's four kinds; each uses every placeholder its kind may use.
LOOP_TEXTS = {
    "plan": "${task}${signature}${examples}",
    "tests": "${task}${signature}${examples}${steps}${criteria}${code}",
    "change_request": (
        "${task}${signature}${examples}${steps}${criteria}${tests}${code}"
        "${earlier_revisions}${reports}${change_requests}"
    ),
    "revise": (
        "${task}${signature}${examples}${steps}${criteria}${tests}${code}"
        "${reports}${change_requests}"
    ),
}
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


def test_a_missing_version_file_is_named(prompts_dir: Path) -> None:
    with pytest.raises(TemplateError, match="the prompt version file VERSION is missing"):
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

    parts = templates.parts("code", {**task_values(TASK), **plan_values()})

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

    parts = templates.parts("code", {**task_values(task), **plan_values()})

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


# The templates of the loop (backlog B-22): there together or not at all.


def test_the_templates_load_with_only_the_kinds_every_variant_needs(prompts_dir: Path) -> None:
    write_prompts(prompts_dir, **STUB_TEXTS)

    loaded = load_templates()

    assert sorted(path.name for path in prompts_dir.iterdir()) == [
        "VERSION",
        "code.txt",
        "repair.txt",
    ]
    assert set(loaded.texts) == {"code", "repair"}
    assert not loaded.has_loop_kinds


def test_the_templates_of_the_loop_are_read_when_all_four_are_there(prompts_dir: Path) -> None:
    write_prompts(prompts_dir, **STUB_TEXTS, **LOOP_TEXTS)

    loaded = load_templates()

    assert loaded == PromptTemplates(version="test-stub", texts={**STUB_TEXTS, **LOOP_TEXTS})
    assert loaded.has_loop_kinds
    assert LOOP_KINDS == ("plan", "tests", "change_request", "revise")


@pytest.mark.parametrize("missing", ["plan", "tests", "change_request", "revise"])
def test_some_templates_of_the_loop_without_the_rest_are_refused(
    prompts_dir: Path, missing: str
) -> None:
    there = {kind: text for kind, text in LOOP_TEXTS.items() if kind != missing}
    write_prompts(prompts_dir, **STUB_TEXTS, **there)

    with pytest.raises(TemplateError, match=rf"together or not at all: .* \['{missing}'\] are"):
        load_templates()


@pytest.mark.parametrize("kind", ["code", "revise"])
def test_a_template_file_that_is_not_utf8_text_is_refused(prompts_dir: Path, kind: str) -> None:
    write_prompts(prompts_dir, **STUB_TEXTS, **LOOP_TEXTS)
    (prompts_dir / f"{kind}.txt").write_bytes(b"${task} \xff\xfe")

    with pytest.raises(TemplateError, match=f"{kind}.txt .* is not UTF-8 text"):
        load_templates()


def test_a_version_file_that_is_not_utf8_text_is_refused(prompts_dir: Path) -> None:
    write_prompts(prompts_dir, **STUB_TEXTS)
    (prompts_dir / "VERSION").write_bytes("v1\n".encode("utf-16"))

    with pytest.raises(TemplateError, match="VERSION in .* is not UTF-8 text"):
        load_templates()


def test_one_template_of_the_loop_alone_is_refused_and_the_missing_ones_are_named() -> None:
    with pytest.raises(TemplateError) as refused:
        PromptTemplates(version="v1", texts={**STUB_TEXTS, "tests": LOOP_TEXTS["tests"]})

    assert "['tests'] are there but ['plan', 'change_request', 'revise'] are missing" in str(
        refused.value
    )


@pytest.mark.parametrize(
    ("kind", "text", "problem"),
    [
        ("plan", "${task}${code}", r"'plan' uses unknown placeholders \['code'\]"),
        ("plan", "${task}${steps}", r"'plan' uses unknown placeholders \['steps'\]"),
        ("tests", "${task}${reports}", r"'tests' uses unknown placeholders \['reports'\]"),
        ("tests", "${task}${tests}", r"'tests' uses unknown placeholders \['tests'\]"),
        ("revise", "${task}${earlier_revisions}", r"'revise' uses unknown placeholders"),
        ("revise", "${task}${output}", r"'revise' uses unknown placeholders \['output'\]"),
        ("change_request", "${code}", r"'change_request' never uses \$\{task\}"),
        ("revise", "  ", "'revise' is missing or empty"),
    ],
)
def test_a_template_of_the_loop_that_is_not_valid_is_refused(
    kind: str, text: str, problem: str
) -> None:
    with pytest.raises(TemplateError, match=problem):
        PromptTemplates(version="v1", texts={**STUB_TEXTS, **LOOP_TEXTS, kind: text})


def test_each_kind_may_use_what_its_call_may_see_in_some_variant() -> None:
    task = ("task", "signature", "examples")

    # The table "What each call can see" (docs/protocol.md, section 3), as placeholders.
    assert PLACEHOLDERS == {
        "code": (*task, "steps", "criteria"),
        "repair": (*task, "output", "problems"),
        "plan": task,
        "tests": (*task, "steps", "criteria", "code"),
        "change_request": (
            *task,
            "steps",
            "criteria",
            "tests",
            "code",
            "earlier_revisions",
            "reports",
            "change_requests",
        ),
        "revise": (*task, "steps", "criteria", "tests", "code", "reports", "change_requests"),
    }


def test_every_kind_is_either_needed_by_every_variant_or_part_of_the_loop() -> None:
    assert set(PLACEHOLDERS) == {*BASE_KINDS, *LOOP_KINDS}
    assert BASE_KINDS == ("code", "repair")


def test_a_kind_that_does_not_exist_is_refused() -> None:
    with pytest.raises(TemplateError, match=r"unknown kinds of prompt template \['dispute'\]"):
        PromptTemplates(version="v1", texts={**STUB_TEXTS, "dispute": "${task}"})


def test_a_text_put_into_the_given_mapping_later_does_not_reach_the_templates() -> None:
    texts = dict(STUB_TEXTS)
    templates = PromptTemplates(version="v1", texts=texts)

    texts.update(LOOP_TEXTS)  # never checked

    assert not templates.has_loop_kinds
    assert set(templates.texts) == {"code", "repair"}
    assert copy.deepcopy(templates) == templates  # still plain data


# Building a request: one value per placeholder of the kind.


def test_the_plan_placeholders_hold_json_lists_of_the_model_and_are_empty_without_a_plan() -> None:
    values = plan_values(steps=["Add a and b.", "Return the sum."], criteria=["add(1, 2) is 3"])

    assert values == {
        "steps": RequestPart(origin="model_output", text='["Add a and b.", "Return the sum."]'),
        "criteria": RequestPart(origin="model_output", text='["add(1, 2) is 3"]'),
    }
    assert [part.text for part in plan_values().values()] == ["", ""]
    assert plan_values(criteria=["é ≠ e"])["criteria"].text == '["é ≠ e"]'  # no escaping
    with pytest.raises(TypeError, match="a list of texts"):
        plan_values(steps="Add a and b.")  # would become a list of characters


def test_the_code_template_shows_the_plan_and_leaves_it_out_when_there_is_none() -> None:
    templates = PromptTemplates(
        version="v1", texts={**STUB_TEXTS, "code": "${task}|${steps}|${criteria}"}
    )
    task = TaskView(text="Write a function.", signature=None)
    with_plan = plan_values(steps=["Add."], criteria=["Sums."])

    assert [part.text for part in templates.parts("code", {**task_values(task), **with_plan})] == [
        "Write a function.",
        "|",
        '["Add."]',
        "|",
        '["Sums."]',
    ]
    assert [
        part.text for part in templates.parts("code", {**task_values(task), **plan_values()})
    ] == ["Write a function.", "|", "|"]


def test_a_request_needs_one_value_for_every_placeholder_of_its_kind_and_no_other() -> None:
    templates = PromptTemplates(version="v1", texts={**STUB_TEXTS, **LOOP_TEXTS})
    extra = {"code": RequestPart(origin="model_output", text="def add(a, b): ...")}

    # The stub of `code` does not use the plan placeholders; a value is needed all the same.
    with pytest.raises(ValueError, match="needs a value for each of .*'steps', 'criteria'"):
        templates.parts("code", task_values(TASK))
    with pytest.raises(ValueError, match="and no other, but got"):
        templates.parts("plan", {**task_values(TASK), **extra})


def test_a_request_of_a_kind_without_a_template_is_refused() -> None:
    templates = PromptTemplates(version="v1", texts=STUB_TEXTS)

    with pytest.raises(TemplateError, match="there is no prompt template 'plan'"):
        templates.parts("plan", task_values(TASK))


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
