# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

import logging
from typing import TypeVar

from anthropic import AsyncAnthropic
from pydantic import BaseModel

from .base import LLMAdapter, LLMResponse, reasoning_level, timed_call

DEFAULT_MODEL = "claude-opus-5-5"
# Requests stream, so a high cap can't hit an HTTP timeout; only generated tokens are billed.
MAX_TOKENS = 64000
# Effort for reasoning-off calls. Current models can't all disable thinking (Opus 5.5 and
# Sonnet 5.5 reject `disabled`), so "off" means the cheapest effort instead.
OFF_EFFORT = "low"
# Models that accept server-side refusal fallback; Haiku 5.5 has none.
_SERVER_FALLBACK_MODELS = frozenset(
    {
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-sonnet-5-5",
    }
)
_SERVER_FALLBACK_BETA = "server-side-fallback-2026-07-01"
log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


def _request_kwargs(
    prompt: str,
    model: str,
    instructions: str | None,
    messages: list[dict] | None,
    reasoning: bool | str | dict,
) -> dict:
    kwargs: dict = {"model": model, "max_tokens": MAX_TOKENS}
    if messages is not None:
        # The API has a top-level `system`, so system turns fold into it (as on Gemini).
        sys_parts = [m["content"] for m in messages if m.get("role") == "system"]
        system = "\n\n".join(sys_parts) if sys_parts else instructions
        kwargs["messages"] = [m for m in messages if m.get("role") != "system"]
        # Multi-turn conversations are append-only, so the prefix is reusable across turns.
        kwargs["cache_control"] = {"type": "ephemeral"}
    else:
        system = instructions
        kwargs["messages"] = [{"role": "user", "content": prompt}]
    if system:
        kwargs["system"] = system
    level = reasoning_level(reasoning)
    if level is None:
        kwargs["output_config"] = {"effort": OFF_EFFORT}
    else:
        thinking: dict = {"type": "adaptive", "display": "summarized"}
        if isinstance(reasoning, dict):
            thinking.update(reasoning)
        kwargs["thinking"] = thinking
        kwargs["output_config"] = {"effort": level}
    if model in _SERVER_FALLBACK_MODELS:
        kwargs["fallbacks"] = "default"
        kwargs["betas"] = [_SERVER_FALLBACK_BETA]
    return kwargs


def _refused(message) -> bool:
    if message.stop_reason != "refusal":
        return False
    details = getattr(message, "stop_details", None)
    log.warning(
        "Anthropic declined the request (model=%s, category=%s)",
        message.model,
        getattr(details, "category", None),
    )
    return True


def _usage_tokens(usage) -> tuple[int | None, int | None, int | None, int | None]:
    """Return (input, output, cache_hit, cache_miss) tokens.

    `usage.input_tokens` counts only the uncached tail, so input is summed across the
    three buckets to report the whole prompt like the other adapters do.
    """
    if usage is None:
        return None, None, None, None
    hit = getattr(usage, "cache_read_input_tokens", None) or 0
    miss = (usage.input_tokens or 0) + (getattr(usage, "cache_creation_input_tokens", None) or 0)
    return hit + miss, usage.output_tokens, hit, miss


def _reasoning_text(message) -> str | None:
    thoughts = [b.thinking for b in message.content if b.type == "thinking" and b.thinking]
    return "\n".join(thoughts).strip() or None


class AnthropicAdapter(LLMAdapter):
    def __init__(self, api_key: str | None = None) -> None:
        self._client = AsyncAnthropic(api_key=api_key) if api_key else AsyncAnthropic()

    async def _stream(self, kwargs: dict):
        async with self._client.beta.messages.stream(**kwargs) as stream:
            return await stream.get_final_message()

    async def complete(
        self,
        prompt: str,
        *,
        model: str | None = None,
        instructions: str | None = None,
        messages: list[dict] | None = None,
        reasoning: bool | str | dict = False,
    ) -> LLMResponse | None:
        kwargs = _request_kwargs(prompt, model or DEFAULT_MODEL, instructions, messages, reasoning)
        message, latency = await timed_call(log, "Anthropic", lambda: self._stream(kwargs))
        if message is None or _refused(message):
            return None
        text = "".join(b.text for b in message.content if b.type == "text").strip()
        if not text:
            return None
        input_tokens, output_tokens, cache_hit, cache_miss = _usage_tokens(message.usage)
        return LLMResponse(
            text=text,
            model=message.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_s=latency,
            reasoning=_reasoning_text(message),
            finish_reason=message.stop_reason,
            cache_hit_tokens=cache_hit,
            cache_miss_tokens=cache_miss,
        )

    async def complete_structured(
        self,
        prompt: str,
        response_model: type[T],
        *,
        model: str | None = None,
        instructions: str | None = None,
        messages: list[dict] | None = None,
        reasoning: bool | str | dict = False,
        trace: dict | None = None,
    ) -> T | None:
        kwargs = _request_kwargs(prompt, model or DEFAULT_MODEL, instructions, messages, reasoning)
        kwargs["output_format"] = response_model
        message, latency = await timed_call(log, "Anthropic", lambda: self._stream(kwargs))
        if message is None or _refused(message):
            return None
        parsed = message.parsed_output
        if parsed is None:
            log.warning("Anthropic structured response had no parsed output")
            return None
        if trace is not None:
            input_tokens, output_tokens, cache_hit, cache_miss = _usage_tokens(message.usage)
            trace["latency_s"] = latency
            trace["model_used"] = message.model
            trace["input_tokens"] = input_tokens
            trace["output_tokens"] = output_tokens
            trace["reasoning"] = _reasoning_text(message)
            trace["cache_hit_tokens"] = cache_hit
            trace["cache_miss_tokens"] = cache_miss
        return parsed
