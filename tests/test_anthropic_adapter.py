# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for the anthropic adapter (providers/llm/anthropic.py).

The HTTP transport is faked underneath the real SDK: each test asserts on the JSON
body the SDK actually sends and feeds it a server-sent-event stream back. No real
API call is ever made.
"""

import json

import httpx2
import pytest
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient
from pydantic import BaseModel, Field

from process.curate import CurateAction, FilterDecisions
from providers.llm import anthropic as an
from providers.llm import get_adapter
from pull.research import ResearchAction


class _Decision(BaseModel):
    verdict: str
    score: int = Field(ge=0, le=10)


def _sse(
    blocks: list[dict],
    *,
    stop_reason: str = "end_turn",
    stop_details: dict | None = None,
    model: str = "claude-opus-5-5",
    usage: dict | None = None,
) -> bytes:
    """Render content blocks as the event stream the Messages API returns."""
    start_usage = {"input_tokens": 10, "output_tokens": 1, **(usage or {})}
    events = [
        (
            "message_start",
            {
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": start_usage,
                }
            },
        )
    ]
    for i, block in enumerate(blocks):
        if block["type"] == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
            delta = {"type": "thinking_delta", "thinking": block["thinking"]}
        else:
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        events += [
            ("content_block_start", {"index": i, "content_block": start}),
            ("content_block_delta", {"index": i, "delta": delta}),
            ("content_block_stop", {"index": i}),
        ]
    events += [
        (
            "message_delta",
            {
                "delta": {
                    "stop_reason": stop_reason,
                    "stop_sequence": None,
                    "stop_details": stop_details,
                },
                "usage": {"output_tokens": 5},
            },
        ),
        ("message_stop", {}),
    ]
    return "".join(
        f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n" for name, data in events
    ).encode()


class _Api:
    """An adapter wired to a canned HTTP response, recording the request."""

    def __init__(self, body: bytes = b"", status: int = 200) -> None:
        self.body = body
        self.status = status
        self.requests: list[httpx2.Request] = []
        self.adapter = an.AnthropicAdapter(api_key="test-key")
        self.adapter._client = AsyncAnthropic(
            api_key="test-key",
            max_retries=0,
            http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(self._handle)),
        )

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return httpx2.Response(
            self.status, content=self.body, headers={"content-type": "text/event-stream"}
        )

    @property
    def sent(self) -> dict:
        return json.loads(self.requests[-1].content)


def _text(text: str = "hello") -> bytes:
    return _sse([{"type": "text", "text": text}])


async def test_complete_returns_text_and_usage():
    api = _Api(_sse([{"type": "text", "text": " hello "}], model="claude-opus-5-5"))
    resp = await api.adapter.complete("hi")
    assert resp.text == "hello"
    assert resp.model == "claude-opus-5-5"
    assert resp.output_tokens == 5
    assert resp.finish_reason == "end_turn"


async def test_single_shot_sends_instructions_as_system():
    api = _Api(_text())
    await api.adapter.complete("the prompt", model="claude-haiku-5-5", instructions="be terse")
    assert api.sent["system"] == "be terse"
    assert api.sent["messages"] == [{"role": "user", "content": "the prompt"}]
    assert "cache_control" not in api.sent


async def test_messages_path_folds_system_and_caches_the_prefix():
    api = _Api(_text())
    convo = [
        {"role": "system", "content": "the criteria"},
        {"role": "user", "content": "items"},
        {"role": "assistant", "content": "SEARCH: x"},
        {"role": "user", "content": "results"},
    ]
    await api.adapter.complete("ignored", instructions="ignored too", messages=convo)
    assert api.sent["system"] == "the criteria"
    assert api.sent["messages"] == convo[1:]
    assert api.sent["cache_control"] == {"type": "ephemeral"}


async def test_cache_accounting_sums_the_whole_prompt():
    api = _Api(
        _sse(
            [{"type": "text", "text": "ok"}],
            usage={
                "input_tokens": 10,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 20,
            },
        )
    )
    resp = await api.adapter.complete("hi")
    assert resp.input_tokens == 130
    assert resp.cache_hit_tokens == 100
    assert resp.cache_miss_tokens == 30


@pytest.mark.parametrize("reasoning", [False, "off", None])
async def test_reasoning_off_omits_thinking_and_uses_low_effort(reasoning):
    api = _Api(_text())
    await api.adapter.complete("p", reasoning=reasoning)
    assert "thinking" not in api.sent
    assert api.sent["output_config"]["effort"] == "low"


@pytest.mark.parametrize(
    "reasoning,effort", [("low", "low"), ("medium", "medium"), ("high", "high"), (True, "high")]
)
async def test_reasoning_level_maps_to_adaptive_thinking_and_effort(reasoning, effort):
    api = _Api(_text())
    await api.adapter.complete("p", reasoning=reasoning)
    assert api.sent["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert api.sent["output_config"]["effort"] == effort


async def test_no_budget_tokens_or_sampling_params_are_sent():
    # All of these return a 400 on current models.
    api = _Api(_text())
    await api.adapter.complete("p", reasoning="high")
    assert "budget_tokens" not in api.sent["thinking"]
    assert not {"temperature", "top_p", "top_k", "tool_choice"} & api.sent.keys()


async def test_reasoning_summary_is_captured():
    api = _Api(
        _sse([{"type": "thinking", "thinking": "weighing it"}, {"type": "text", "text": "done"}])
    )
    resp = await api.adapter.complete("p", reasoning="high")
    assert resp.text == "done"
    assert resp.reasoning == "weighing it"


@pytest.mark.parametrize(
    "model",
    [
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-sonnet-5-5",
    ],
)
async def test_fallback_models_opt_into_server_side_fallback(model):
    api = _Api(_sse([{"type": "text", "text": "ok"}], model=model))
    await api.adapter.complete("p", model=model)
    assert api.sent["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in api.requests[-1].headers["anthropic-beta"]


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-opus-4-8"])
async def test_other_models_send_no_fallback(model):
    api = _Api(_sse([{"type": "text", "text": "ok"}], model=model))
    await api.adapter.complete("p", model=model)
    assert "fallbacks" not in api.sent


async def test_response_model_reports_the_model_that_served_it():
    api = _Api(_sse([{"type": "text", "text": "ok"}], model="claude-opus-4-8"))
    resp = await api.adapter.complete("p", model="claude-opus-5-5")
    assert resp.model == "claude-opus-4-8"


async def test_structured_uses_native_output_format_and_fills_trace():
    api = _Api(_sse([{"type": "text", "text": '{"verdict": "pass", "score": 7}'}]))
    trace: dict = {}
    out = await api.adapter.complete_structured("p", _Decision, trace=trace)
    assert out == _Decision(verdict="pass", score=7)
    fmt = api.sent["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["additionalProperties"] is False
    assert "tools" not in api.sent
    assert trace["model_used"] == "claude-opus-5-5"
    assert trace["output_tokens"] == 5
    assert trace["cache_hit_tokens"] == 0
    assert "latency_s" in trace


async def test_structured_keeps_effort_alongside_format():
    api = _Api(_sse([{"type": "text", "text": '{"verdict": "pass", "score": 7}'}]))
    await api.adapter.complete_structured("p", _Decision, reasoning="medium")
    assert api.sent["output_config"]["effort"] == "medium"
    assert "format" in api.sent["output_config"]


async def test_structured_messages_path_adds_no_schema_turn():
    # The schema travels in output_config, so the conversation stays append-only.
    api = _Api(_sse([{"type": "text", "text": '{"verdict": "pass", "score": 7}'}]))
    convo = [{"role": "user", "content": "items"}]
    await api.adapter.complete_structured("", _Decision, messages=convo)
    assert api.sent["messages"] == convo


@pytest.mark.parametrize("response_model", [FilterDecisions, CurateAction, ResearchAction])
async def test_real_response_models_produce_an_accepted_schema(response_model):
    api = _Api(_text("{}"))
    await api.adapter.complete_structured("p", response_model)

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node.get("additionalProperties") is False
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(api.sent["output_config"]["format"]["schema"])


async def test_filter_decisions_round_trip():
    api = _Api(_text('{"items": [{"id": 3, "passes": true, "reason": "new"}], "coverage": []}'))
    out = await api.adapter.complete_structured("p", FilterDecisions)
    assert out.items[0].id == 3
    assert out.items[0].passes is True
    assert out.coverage == []


async def test_get_adapter_builds_without_credentials(monkeypatch: pytest.MonkeyPatch):
    # Handles are built for every configured section at startup, whether or not they run.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert isinstance(get_adapter("anthropic"), an.AnthropicAdapter)


async def test_structured_invalid_json_returns_none():
    api = _Api(_text("not json"))
    assert await api.adapter.complete_structured("p", _Decision) is None


async def test_structured_schema_mismatch_returns_none():
    api = _Api(_text('{"verdict": "pass", "score": "many"}'))
    assert await api.adapter.complete_structured("p", _Decision) is None


async def test_structured_constraint_violation_returns_none():
    # `le=10` is stripped from the schema sent to the API, so the client must enforce it.
    api = _Api(_text('{"verdict": "pass", "score": 99}'))
    assert await api.adapter.complete_structured("p", _Decision) is None


async def test_refusal_returns_none_so_the_chain_can_fall_back():
    api = _Api(_sse([], stop_reason="refusal", stop_details={"type": "refusal", "category": "bio"}))
    assert await api.adapter.complete("p") is None


async def test_structured_refusal_returns_none():
    api = _Api(_sse([], stop_reason="refusal", stop_details={"type": "refusal", "category": "bio"}))
    assert await api.adapter.complete_structured("p", _Decision) is None


async def test_empty_text_returns_none():
    api = _Api(_text("   "))
    assert await api.adapter.complete("p") is None


@pytest.mark.parametrize("status", [400, 401, 429, 500])
async def test_http_errors_fail_open(status):
    api = _Api(b'{"type":"error","error":{"type":"api_error","message":"nope"}}', status=status)
    assert await api.adapter.complete("p") is None
    assert await api.adapter.complete_structured("p", _Decision) is None
