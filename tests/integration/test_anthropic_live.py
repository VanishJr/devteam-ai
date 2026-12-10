"""One real call to Claude through the adapter (backlog B-13).

It costs money, so it is marked `live` and never runs by default (AGENTS.md, rule 8).
Run it only with a team member's OK:

    uv run pytest -m live tests/integration/test_anthropic_live.py -s

The test reads the key, the model and the effort level from the settings, so `.env` must
hold `ANTHROPIC_API_KEY`. It makes one paid call with a prompt of two short lines and a
response limit of 1,024 tokens, and one token count, which is free of charge.
"""

import json

import pytest

from devteam.config import Settings
from devteam.llm.anthropic_adapter import AnthropicAdapter
from devteam.llm.client import LLMRequest, RequestPart

pytestmark = pytest.mark.live

RESPONSE_LIMIT = 1024  # room for thinking and one short JSON object

REQUEST = LLMRequest(
    role="single",
    call_kind="code",
    prompt_version="live-test",
    parts=[
        RequestPart(origin="template", text="Answer with the JSON object only.\n"),
        RequestPart(origin="task_field", text="What is 2 + 3?"),
    ],
    output_schema={
        "type": "object",
        "properties": {"answer": {"type": "integer"}},
        "required": ["answer"],
        "additionalProperties": False,
    },
)


def test_one_real_call_returns_text_usage_and_the_model_id() -> None:
    adapter = AnthropicAdapter.from_settings(Settings())

    counted = adapter.count_input_tokens(REQUEST)
    response = adapter.complete(REQUEST, max_output_tokens=RESPONSE_LIMIT)

    # Shown with `-s`: how close the count before the call is to the usage after it.
    print(f"counted {counted} input tokens; {response.usage}; model {response.model_id}")
    assert response.stop == "end"
    assert json.loads(response.text) == {"answer": 5}
    assert response.model_id.startswith("claude-")
    assert counted > 0
    assert response.usage.input_tokens > 0
    assert 0 < response.usage.output_tokens <= RESPONSE_LIMIT
    assert response.usage.cached_input_tokens == 0  # benchmark mode: no prompt caching
