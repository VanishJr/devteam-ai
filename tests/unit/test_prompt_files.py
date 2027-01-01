"""The prompt templates of the repository (backlog B-16), as `devteam run` loads them.

Every other test uses stub templates, so that none depends on the wording. These tests read
the real folder `src/devteam/agents/prompts/` and call no model.
"""

import re
from itertools import pairwise

import pytest

from devteam.agents.templates import PLACEHOLDERS, PROMPTS_DIR, load_templates, task_values
from devteam.domain.models import TaskView
from devteam.llm.client import RequestPart

# The placeholders `code` and `repair` have at B-16, written out. B-22 lets `code` use the
# plan's placeholders too, which are always empty in `single-oneshot`: a template may use
# more than these, never fewer.
USED = {
    "code": {"task", "signature", "examples"},
    "repair": {"task", "signature", "examples", "output", "problems"},
}
# A benchmark task: no examples. Without a signature, as in the fallback mode of B-05.
BARE_TASK = TaskView(text="Write a function that adds two numbers.", signature=None)


def test_the_templates_load_and_their_version_has_an_entry_in_the_tuning_log() -> None:
    templates = load_templates()

    assert set(USED) <= set(templates.texts)
    tuning_log = (PROMPTS_DIR / "TUNING.md").read_text(encoding="utf-8")
    assert re.search(rf"^## {re.escape(templates.version)} ", tuning_log, re.MULTILINE)


def test_code_and_repair_use_every_placeholder_of_their_kind() -> None:
    templates = load_templates()

    for kind, placeholders in USED.items():
        used = set(re.findall(r"\$\{(\w+)\}", templates.texts[kind]))
        assert placeholders <= used, kind


def test_with_the_loop_every_template_uses_every_placeholder_of_its_kind() -> None:
    """A template that leaves a placeholder out hides that value in every variant.

    Nothing else would notice: a `code.txt` without `${steps}` makes the coder of `team`
    work without the plan, so `team` would differ from `team-noplanner` only in its tests.
    Without the loop's templates `code.txt` may leave the plan out: `single-oneshot` has none.
    """
    templates = load_templates()
    if not templates.has_loop_kinds:
        pytest.skip("the templates of the loop are not written yet (backlog B-23)")

    for kind, text in templates.texts.items():
        used = set(re.findall(r"\$\{(\w+)\}", text))
        assert used == set(PLACEHOLDERS[kind]), kind


def test_the_templates_read_well_when_every_value_that_may_be_empty_is_empty() -> None:
    templates = load_templates()

    # Only `code` and `repair`: the loop's kinds have values that are never empty, such as
    # the code in `revise`, and come with their own test (B-23).
    for kind in USED:
        # Every value empty but the task and the problems: a failed validation names one.
        values = {name: RequestPart(origin="model_output", text="") for name in PLACEHOLDERS[kind]}
        values.update(task_values(BARE_TASK))
        if "problems" in values:
            values["problems"] = RequestPart(origin="model_output", text="json_invalid")
        # Blank lines at the very end are left out: they hold nothing to read.
        prompt = "".join(part.text for part in templates.parts(kind, values)).rstrip()

        assert "\n\n\n" not in prompt, kind  # no gap where an empty value was
        lines = [line.strip() for line in prompt.splitlines() if line.strip()]
        # A heading is a line that ends with a colon, or a Markdown heading.
        headings = [line.endswith(":") or line.startswith("#") for line in lines]
        assert not headings[-1], kind  # the prompt does not end with a heading
        # No heading followed by another heading instead of its content.
        assert not any(this and next_ for this, next_ in pairwise(headings)), kind


def test_no_template_holds_an_assert() -> None:
    templates = load_templates()

    for kind, text in templates.texts.items():
        assert "assert" not in text.lower(), kind
