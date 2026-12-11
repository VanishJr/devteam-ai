"""The Claude adapter (backlog B-13), tested without a network.

The adapter runs on the real `anthropic` SDK. Only the HTTP transport is replaced:
`FakeApi` answers in place of the Claude API and keeps every request. So the tests see
the request the SDK really builds and the error the SDK really raises for a status code,
and no test opens a connection or needs a key.
"""

import inspect
import json
import subprocess
import sys
from importlib.metadata import version
from typing import Any, get_type_hints

import httpx2
import pytest

from devteam.config import Settings, SettingsError
from devteam.llm.anthropic_adapter import AnthropicAdapter
from devteam.llm.budget import InputTokenCounter
from devteam.llm.call_log import CallLog, RunKey, read_calls
from devteam.llm.client import LLMClient, LLMRequest, RequestPart, TokenUsage
from devteam.llm.gateway import (
    BilledResponseError,
    Gateway,
    ProviderError,
    TransientProviderError,
)
from devteam.storage import db

KEY = "test-key-not-real"
MODEL = "claude-haiku-5-5"
SCHEMA = {
    "type": "object",
    "properties": {"code": {"type": "string"}},
    "required": ["code"],
    "additionalProperties": False,
}


RUN = RunKey(sweep_id="sweep-1", task_id="11", variant="single-oneshot", repetition=1)


@pytest.fixture
def conn():
    """A migrated database in memory for the call log of a gateway."""
    connection = db.connect(":memory:")
    db.migrate(connection)
    yield connection
    connection.close()


def logged_gateway(adapter: AnthropicAdapter, conn, **options: Any) -> Gateway:
    """A gateway in front of `adapter` whose call log stores the adapter's parameters."""
    log = CallLog(conn, RUN, adapter.call_parameters)
    return Gateway(adapter, log, token_cap=30_000, **options)


def counted(input_tokens: int = 61) -> httpx2.Response:
    """An answer of the token-counting endpoint. The gateway counts before every call."""
    return httpx2.Response(200, json={"input_tokens": input_tokens})


def request(**changes: object) -> LLMRequest:
    fields = {
        "role": "coder",
        "call_kind": "code",
        "prompt_version": "v1",
        "parts": [
            RequestPart(origin="template", text="Write the function.\n"),
            RequestPart(origin="task_field", text="Return the sum of two numbers."),
        ],
        "output_schema": None,
    }
    return LLMRequest(**(fields | changes))


def message(**changes: object) -> httpx2.Response:
    """A successful answer of the Messages endpoint."""
    body = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [{"type": "text", "text": "def add(a, b): return a + b"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 50, "output_tokens": 12},
    }
    return httpx2.Response(200, json=body | changes)


def api_error(status: int, error_type: str, text: str, **details: str) -> httpx2.Response:
    """An error answer in the format of the Claude API."""
    error: dict[str, Any] = {"type": error_type, "message": text}
    if details:
        error["details"] = details
    body = {"type": "error", "error": error, "request_id": "req_test"}
    return httpx2.Response(status, json=body)


class FakeApi:
    """Answers in place of the Claude API: one prepared answer per request, in order."""

    def __init__(self, *answers: httpx2.Response | Exception) -> None:
        self._answers = list(answers)
        self.requests: list[httpx2.Request] = []

    def _answer(self, sent: httpx2.Request) -> httpx2.Response:
        self.requests.append(sent)
        if not self._answers:
            raise AssertionError(f"request {len(self.requests)} was not expected")
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._answer)

    def adapter(self, **changes: str) -> AnthropicAdapter:
        fields = {"api_key": KEY, "model": MODEL, "effort": "medium"}
        return AnthropicAdapter(**(fields | changes), transport=self.transport())

    def body(self, number: int = 1) -> dict[str, Any]:
        """The JSON body of request `number`, counted from 1."""
        return json.loads(self.requests[number - 1].content)


# --- the request goes through the official SDK -------------------------------------------


def test_adapter_has_the_signature_of_the_client_protocol() -> None:
    assert inspect.signature(AnthropicAdapter.complete) == inspect.signature(LLMClient.complete)
    assert get_type_hints(AnthropicAdapter.complete) == get_type_hints(LLMClient.complete)


def test_complete_sends_one_request_to_the_messages_endpoint_through_the_sdk() -> None:
    api = FakeApi(message())
    api.adapter().complete(request(), max_output_tokens=800)

    assert len(api.requests) == 1
    sent = api.requests[0]
    assert (sent.method, str(sent.url)) == ("POST", "https://api.anthropic.com/v1/messages")
    assert sent.headers["x-stainless-lang"] == "python"  # the SDK built the request
    assert KEY in sent.headers.get("authorization", "") + sent.headers.get("x-api-key", "")
    assert api.body()["model"] == MODEL
    assert api.body()["max_tokens"] == 800


def test_the_parts_are_joined_in_order_with_nothing_added_between_them() -> None:
    api = FakeApi(message())
    api.adapter().complete(request(), max_output_tokens=800)

    assert api.body()["messages"] == [
        {"role": "user", "content": "Write the function.\nReturn the sum of two numbers."}
    ]
    assert "system" not in api.body()


def test_a_request_without_any_text_is_rejected_before_a_request_is_sent() -> None:
    api = FakeApi()
    empty = request(parts=[RequestPart(origin="template", text=" \n")])

    with pytest.raises(ProviderError, match="no text"):
        api.adapter().complete(empty, max_output_tokens=800)
    assert api.requests == []


def test_a_response_limit_as_large_as_the_token_cap_is_sent_without_streaming() -> None:
    api = FakeApi(message())
    api.adapter().complete(request(), max_output_tokens=30000)

    assert api.body()["max_tokens"] == 30000
    assert "stream" not in api.body()


def test_a_call_waits_five_seconds_for_a_connection_and_ten_minutes_for_a_response() -> None:
    api = FakeApi(message())
    api.adapter().complete(request(), max_output_tokens=800)

    timeout = api.requests[0].extensions["timeout"]
    assert (timeout["connect"], timeout["read"]) == (5.0, 600.0)


# --- output and token usage --------------------------------------------------------------


def test_the_response_text_is_the_text_blocks_without_the_thinking_blocks() -> None:
    content = [
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "text", "text": "def add(a, b):"},
        {"type": "text", "text": " return a + b"},
    ]
    response = FakeApi(message(content=content)).adapter().complete(request(), 800)

    assert response.text == "def add(a, b): return a + b"
    assert response.stop == "end"


def test_output_tokens_are_taken_as_reported_because_they_include_thinking() -> None:
    usage = {
        "input_tokens": 50,
        "output_tokens": 40,
        "output_tokens_details": {"thinking_tokens": 28},
    }
    response = FakeApi(message(usage=usage)).adapter().complete(request(), 800)

    assert response.usage == TokenUsage(input_tokens=50, output_tokens=40)


def test_cached_tokens_are_added_to_the_input_tokens_and_reported_as_cached() -> None:
    usage = {
        "input_tokens": 100,
        "cache_read_input_tokens": 30,
        "cache_creation_input_tokens": 20,
        "output_tokens": 12,
    }
    response = FakeApi(message(usage=usage)).adapter().complete(request(), 800)

    assert response.usage == TokenUsage(input_tokens=150, output_tokens=12, cached_input_tokens=30)


def test_cache_fields_that_are_null_count_as_zero() -> None:
    usage = {
        "input_tokens": 50,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
        "output_tokens": 12,
    }
    response = FakeApi(message(usage=usage)).adapter().complete(request(), 800)

    assert response.usage == TokenUsage(input_tokens=50, output_tokens=12)


def test_the_model_id_returned_by_the_provider_is_stored_with_the_response() -> None:
    api = FakeApi(message(model="claude-haiku-5-5-as-returned"))
    response = api.adapter(model=MODEL).complete(request(), 800)

    assert response.model_id == "claude-haiku-5-5-as-returned"


# --- effort level and call parameters ----------------------------------------------------


def settings(**values: object) -> Settings:
    """Settings from the given values only, without the environment's `.env` file."""
    return Settings(_env_file=None, **values)


def test_the_effort_level_and_the_model_come_from_the_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("DEVTEAM_PROVIDER", "DEVTEAM_MODEL", "DEVTEAM_EFFORT", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    api = FakeApi(message())
    adapter = AnthropicAdapter.from_settings(
        settings(ANTHROPIC_API_KEY=KEY, model="claude-sonnet-5-5", effort="low"),
        transport=api.transport(),
    )
    adapter.complete(request(), 800)

    assert api.body()["output_config"] == {"effort": "low"}
    assert api.body()["model"] == "claude-sonnet-5-5"
    assert KEY in api.requests[0].headers.get("authorization", "") + api.requests[0].headers.get(
        "x-api-key", ""
    )


def test_every_request_asks_for_adaptive_thinking_at_the_effort_level() -> None:
    api = FakeApi(message())
    api.adapter(effort="high").complete(request(), 800)

    assert api.body()["thinking"] == {"type": "adaptive"}
    assert api.body()["output_config"]["effort"] == "high"


def test_call_parameters_give_the_call_log_the_effort_and_the_model() -> None:
    parameters = FakeApi().adapter(effort="high").call_parameters

    assert parameters == {
        "provider": "anthropic",
        "model": MODEL,
        "effort": "high",
        "thinking": "adaptive",
        "prompt_caching": False,
        "sdk_max_retries": 0,
        "timeout_s": 600.0,
        "sdk_version": version("anthropic"),
    }
    assert json.loads(json.dumps(parameters)) == parameters


@pytest.mark.parametrize("effort", ["", "Medium", "minimal", "none"])
def test_an_unknown_effort_level_is_rejected_when_the_adapter_is_built(effort: str) -> None:
    with pytest.raises(SettingsError, match="DEVTEAM_EFFORT"):
        FakeApi().adapter(effort=effort)


def test_an_adapter_without_a_key_or_a_model_is_not_built() -> None:
    with pytest.raises(SettingsError, match="ANTHROPIC_API_KEY"):
        FakeApi().adapter(api_key="")
    with pytest.raises(SettingsError, match="DEVTEAM_MODEL"):
        FakeApi().adapter(model="")


def test_from_settings_fails_without_the_claude_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(SettingsError, match="ANTHROPIC_API_KEY"):
        AnthropicAdapter.from_settings(settings(provider="anthropic"))


def test_from_settings_refuses_another_provider() -> None:
    gemini = settings(provider="gemini", GEMINI_API_KEY="gemini-key", ANTHROPIC_API_KEY=KEY)
    with pytest.raises(SettingsError, match="DEVTEAM_PROVIDER"):
        AnthropicAdapter.from_settings(gemini)


def test_key_and_address_come_from_the_parameters_not_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-from-the-environment")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token-from-the-environment")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.invalid")
    api = FakeApi(message())
    api.adapter().complete(request(), 800)

    sent = api.requests[0]
    assert sent.url.host == "api.anthropic.com"
    assert "from-the-environment" not in str(sorted(sent.headers.items()))


# --- output against a schema -------------------------------------------------------------


def test_output_is_requested_against_the_schema_of_the_request() -> None:
    api = FakeApi(message(content=[{"type": "text", "text": '{"code": "pass"}'}]))
    response = api.adapter().complete(request(output_schema=SCHEMA), 800)

    assert api.body()["output_config"]["format"] == {"type": "json_schema", "schema": SCHEMA}
    assert response.text == '{"code": "pass"}'


def test_a_request_without_a_schema_asks_for_no_format() -> None:
    api = FakeApi(message())
    api.adapter().complete(request(output_schema=None), 800)

    assert "format" not in api.body()["output_config"]


def test_a_constraint_the_api_does_not_accept_moves_into_the_description() -> None:
    schema = {
        "type": "object",
        "properties": {"code": {"type": "string", "minLength": 1}},
        "required": ["code"],
    }
    api = FakeApi(message())
    api.adapter().complete(request(output_schema=schema), 800)

    sent = api.body()["output_config"]["format"]["schema"]
    assert "minLength" not in sent["properties"]["code"]
    assert "minLength: 1" in sent["properties"]["code"]["description"]
    assert sent["additionalProperties"] is False
    assert schema["properties"]["code"] == {"type": "string", "minLength": 1}  # not changed


def test_the_adapter_does_not_validate_the_text_against_the_schema() -> None:
    api = FakeApi(message(content=[{"type": "text", "text": "not JSON at all"}]))
    response = api.adapter().complete(request(output_schema=SCHEMA), 800)

    assert response.text == "not JSON at all"


@pytest.mark.parametrize(
    "schema",
    [
        {"properties": {}},
        {"type": "object", "properties": {"code": True}},
        {"type": "object", "properties": ["code"]},
    ],
)
def test_a_schema_that_cannot_be_sent_is_a_provider_error_and_no_request_is_sent(
    schema: dict[str, Any],
) -> None:
    api = FakeApi()
    with pytest.raises(ProviderError, match="output schema") as raised:
        api.adapter().complete(request(output_schema=schema), 800)

    assert not isinstance(raised.value, TransientProviderError)
    assert api.requests == []


# --- errors and retries ------------------------------------------------------------------

TRANSIENT_ANSWERS = [
    (429, "rate_limit_error"),
    (500, "api_error"),
    (503, "api_error"),
    (529, "overloaded_error"),
    (408, "timeout_error"),
]
REJECTED_ANSWERS = [
    (400, "invalid_request_error"),
    (401, "authentication_error"),
    (403, "permission_error"),
    (404, "not_found_error"),
    (413, "request_too_large"),
]


@pytest.mark.parametrize(("status", "error_type"), TRANSIENT_ANSWERS)
def test_a_rate_limit_or_server_error_is_transient_and_the_sdk_does_not_retry_it(
    status: int, error_type: str
) -> None:
    api = FakeApi(api_error(status, error_type, "try again later"))

    with pytest.raises(TransientProviderError, match=str(status)):
        api.adapter().complete(request(), 800)
    assert len(api.requests) == 1  # the SDK's own retries are off


@pytest.mark.parametrize(
    "failure",
    [httpx2.ConnectError("connection refused"), httpx2.ReadTimeout("no answer in time")],
)
def test_a_failed_connection_or_a_timeout_is_transient(failure: Exception) -> None:
    api = FakeApi(failure)

    with pytest.raises(TransientProviderError):
        api.adapter().complete(request(), 800)
    assert len(api.requests) == 1


@pytest.mark.parametrize(("status", "error_type"), REJECTED_ANSWERS)
def test_any_other_error_is_raised_once_with_the_status_and_the_providers_message(
    status: int, error_type: str
) -> None:
    api = FakeApi(api_error(status, error_type, "max_tokens: must be at least 1"))

    with pytest.raises(ProviderError) as raised:
        api.adapter().complete(request(), 800)

    assert not isinstance(raised.value, TransientProviderError)
    text = str(raised.value)
    assert str(status) in text
    assert "max_tokens: must be at least 1" in text
    assert "req_test" in text  # the request id, for a question to the provider
    assert KEY not in text
    assert len(api.requests) == 1


@pytest.mark.parametrize("code", ["enforced_spend_limit_reached", "contract_spend_limit_reached"])
def test_a_spend_limit_is_not_transient_although_its_status_is_429(code: str) -> None:
    api = FakeApi(api_error(429, "rate_limit_error", "spend limit reached", error_code=code))

    with pytest.raises(ProviderError) as raised:
        api.adapter().complete(request(), 800)
    assert not isinstance(raised.value, TransientProviderError)


def test_the_wait_the_provider_asks_for_is_part_of_the_error_message() -> None:
    answer = api_error(429, "rate_limit_error", "slow down")
    answer.headers["retry-after"] = "30"

    with pytest.raises(TransientProviderError, match="retry-after: 30 s"):
        FakeApi(answer).adapter().complete(request(), 800)


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(200, text="<html>Sign in to the network</html>"),
        httpx2.Response(200, content=b"not JSON", headers={"content-type": "application/json"}),
        httpx2.Response(200, json={"id": "msg_test", "type": "message", "usage": None}),
    ],
)
def test_an_answer_that_is_not_a_message_is_a_provider_error(answer: httpx2.Response) -> None:
    with pytest.raises(ProviderError) as raised:
        FakeApi(answer).adapter().complete(request(), 800)
    assert not isinstance(raised.value, TransientProviderError)


def test_an_answer_that_is_not_a_count_is_a_provider_error() -> None:
    api = FakeApi(httpx2.Response(200, text="<html>Sign in to the network</html>"))

    with pytest.raises(ProviderError, match="not a count"):
        api.adapter().count_input_tokens(request())


def test_a_prompt_that_cannot_be_encoded_is_a_provider_error() -> None:
    api = FakeApi(message())
    broken = request(parts=[RequestPart(origin="sandbox_output", text="half a character \ud83d")])

    with pytest.raises(ProviderError) as raised:
        api.adapter().complete(broken, 800)
    assert not isinstance(raised.value, TransientProviderError)


def test_the_gateway_retries_a_transient_error_of_the_adapter_with_backoff(conn) -> None:
    api = FakeApi(
        counted(),
        api_error(529, "overloaded_error", "Overloaded"),
        api_error(429, "rate_limit_error", "slow down"),
        message(),
    )
    pauses: list[float] = []
    adapter = api.adapter()
    gateway = logged_gateway(adapter, conn, sleep=pauses.append)

    response = gateway.complete(request(), 800)

    assert response.text == "def add(a, b): return a + b"
    # One count, then three attempts: every attempt is one call the gateway can log.
    assert len(api.requests) == 4
    assert pauses == [2.0, 4.0]
    calls = read_calls(conn, RUN.sweep_id)
    assert [c.outcome for c in calls] == ["transient_error", "transient_error", "response"]
    assert all(c.parameters == adapter.call_parameters for c in calls)


def test_the_gateway_does_not_repeat_a_request_the_provider_rejected(conn) -> None:
    api = FakeApi(counted(), api_error(400, "invalid_request_error", "prompt is too long"))
    pauses: list[float] = []

    with pytest.raises(ProviderError, match="prompt is too long"):
        logged_gateway(api.adapter(), conn, sleep=pauses.append).complete(request(), 800)
    assert (len(api.requests), pauses) == (2, [])  # the count and one call


# --- refusal and cut-off response --------------------------------------------------------


def test_a_refusal_is_a_response_with_stop_refusal_not_an_error(conn) -> None:
    refusal = message(
        content=[],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": "cyber", "explanation": "declined"},
        usage={"input_tokens": 50, "output_tokens": 3},
    )
    api = FakeApi(counted(), refusal)
    response = logged_gateway(api.adapter(), conn, sleep=lambda _: None).complete(request(), 800)

    assert (response.stop, response.text) == ("refusal", "")
    assert response.usage == TokenUsage(input_tokens=50, output_tokens=3)
    assert len(api.requests) == 2  # the count and one call: not repeated


def test_a_cut_off_response_is_a_response_with_stop_max_tokens_and_its_usage(conn) -> None:
    cut_off = message(
        content=[
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": "def add(a,"},
        ],
        stop_reason="max_tokens",
        usage={"input_tokens": 50, "output_tokens": 800},
    )
    api = FakeApi(counted(), cut_off)
    # 800 is the caller's own limit, far below the budget: the response is returned.
    response = logged_gateway(api.adapter(), conn, sleep=lambda _: None).complete(request(), 800)

    assert (response.stop, response.text) == ("max_tokens", "def add(a,")
    assert response.usage == TokenUsage(input_tokens=50, output_tokens=800)
    assert len(api.requests) == 2


@pytest.mark.parametrize(
    ("reason", "stop"),
    [
        ("end_turn", "end"),
        ("stop_sequence", "end"),
        ("max_tokens", "max_tokens"),
        ("model_context_window_exceeded", "max_tokens"),
        ("refusal", "refusal"),
    ],
)
def test_every_stop_reason_of_the_provider_has_one_stop_value(reason: str, stop: str) -> None:
    response = FakeApi(message(stop_reason=reason)).adapter().complete(request(), 800)

    assert response.stop == stop


@pytest.mark.parametrize("reason", ["tool_use", "pause_turn", None])
def test_a_stop_reason_that_cannot_follow_our_request_is_a_provider_error(
    reason: str | None,
) -> None:
    api = FakeApi(message(stop_reason=reason))

    with pytest.raises(BilledResponseError, match="does not expect") as raised:
        api.adapter().complete(request(), 800)
    assert not isinstance(raised.value, TransientProviderError)
    assert "50 input and 12 output tokens" in str(raised.value)  # the response was paid for
    assert raised.value.usage == TokenUsage(input_tokens=50, output_tokens=12)


def test_a_billed_response_carries_its_cached_tokens_inside_the_input_tokens() -> None:
    usage = {
        "input_tokens": 50,
        "output_tokens": 12,
        "cache_read_input_tokens": 30,
        "cache_creation_input_tokens": 20,
    }
    api = FakeApi(message(stop_reason="pause_turn", usage=usage))

    with pytest.raises(BilledResponseError) as raised:
        api.adapter().complete(request(), 800)
    assert raised.value.usage == TokenUsage(
        input_tokens=100, output_tokens=12, cached_input_tokens=30
    )


# --- benchmark mode: no prompt caching, no fallback model --------------------------------


def test_a_request_has_no_prompt_caching_and_no_fallback_model() -> None:
    api = FakeApi(message(), httpx2.Response(200, json={"input_tokens": 61}))
    adapter = api.adapter()
    adapter.complete(request(output_schema=SCHEMA), 800)
    adapter.count_input_tokens(request(output_schema=SCHEMA))

    assert set(api.body(1)) == {"model", "max_tokens", "messages", "thinking", "output_config"}
    assert set(api.body(2)) == {"model", "messages", "thinking", "output_config"}
    for sent in api.requests:
        assert b"cache_control" not in sent.content
        assert b"fallback" not in sent.content
        assert "anthropic-beta" not in sent.headers  # a fallback model needs a beta header


# --- counting input tokens before a call (for the budget check, B-14) --------------------


def test_the_adapter_has_the_signature_of_the_counter_protocol() -> None:
    method, protocol = AnthropicAdapter.count_input_tokens, InputTokenCounter.count_input_tokens
    assert inspect.signature(method) == inspect.signature(protocol)
    assert get_type_hints(method) == get_type_hints(protocol)


def test_count_input_tokens_returns_the_number_the_provider_counts() -> None:
    api = FakeApi(httpx2.Response(200, json={"input_tokens": 61}))

    assert api.adapter().count_input_tokens(request()) == 61
    assert str(api.requests[0].url) == "https://api.anthropic.com/v1/messages/count_tokens"


def test_counting_sends_exactly_what_the_call_sends_except_the_response_limit() -> None:
    api = FakeApi(httpx2.Response(200, json={"input_tokens": 61}), message())
    adapter = api.adapter()
    adapter.count_input_tokens(request(output_schema=SCHEMA))
    adapter.complete(request(output_schema=SCHEMA), 800)

    assert api.body(1) | {"max_tokens": 800} == api.body(2)


def test_counting_fails_with_the_same_error_types_as_a_call() -> None:
    overloaded = FakeApi(api_error(529, "overloaded_error", "Overloaded"))
    with pytest.raises(TransientProviderError):
        overloaded.adapter().count_input_tokens(request())
    assert len(overloaded.requests) == 1

    rejected = FakeApi(api_error(401, "authentication_error", "invalid x-api-key"))
    with pytest.raises(ProviderError) as raised:
        rejected.adapter().count_input_tokens(request())
    assert not isinstance(raised.value, TransientProviderError)


# --- the package does not load the SDK ---------------------------------------------------


def test_importing_the_llm_package_and_the_gateway_does_not_load_the_sdk() -> None:
    code = (
        "import sys, devteam.llm, devteam.llm.client, devteam.llm.gateway, devteam.llm.fake\n"
        "sys.exit(1 if 'anthropic' in sys.modules else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
