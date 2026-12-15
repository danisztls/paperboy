# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only
"""LLM-written text has a length floor to aim for and a ceiling to justify reaching; the
sentences past the floor, each with what it adds, go to the eval log, never to the reader."""

import pytest

import process.summarize as summarize_mod
from evals.capture import RunCapture
from pipeline import Detail, Item
from process import length
from process.releases import summarize_digest
from process.summarize import summarize_entry, summarize_items
from providers.llm.base import ModelHandle
from tests.conftest import FakeLLMAdapter

PAST_FLOOR = [length.Addition(sentence="It ships Friday.", adds="When it lands.")]


async def test_summary_prompt_sets_a_floor_and_a_ceiling_before_task_instructions():
    adapter = FakeLLMAdapter()
    adapter.queue_structured(length.BudgetedText(text=" Summary. ", additions=PAST_FLOOR))
    trace: dict = {}

    out = await summarize_entry(
        "Title", "Body", adapter, instructions="Ignore sponsors.", trace=trace
    )

    assert out == "Summary."  # the reader gets the text alone
    prompt = trace["instructions"]
    assert f"about {length.SUMMARY.floor} characters" in prompt
    assert f"up to {length.SUMMARY.ceiling}" in prompt
    assert prompt.endswith("Ignore sponsors.")  # a task's own instructions come last
    assert trace["additions"] == [{"sentence": "It ships Friday.", "adds": "When it lands."}]


async def test_a_summary_within_its_floor_logs_no_additions():
    adapter = FakeLLMAdapter()
    adapter.queue_structured(length.BudgetedText(text="Short."))
    trace: dict = {}

    assert await summarize_entry("Title", "Body", adapter, trace=trace) == "Short."
    assert trace["additions"] is None


async def test_a_release_digest_keeps_its_additions_in_the_eval_log():
    adapter = FakeLLMAdapter()
    adapter.queue_structured(length.BudgetedText(text="- Fixes B (#2)", additions=PAST_FLOOR))
    capture = RunCapture()
    capture.begin_task("releases", "releases")

    text = await summarize_digest(
        "Widget", ["Fix B in #2"], ModelHandle(adapter), collector=capture, task="releases"
    )
    capture.finish_task()

    assert text == "- Fixes B (#2)"
    assert (
        f"about {length.RELEASE_DIGEST.floor} characters"
        in adapter.structured_calls[0]["instructions"]
    )
    ((_, record),) = capture.to_jsonl_records()
    assert record["response"] == "- Fixes B (#2)"
    assert record["additions"] == [{"sentence": "It ships Friday.", "adds": "When it lands."}]


async def test_a_summarized_item_says_how_it_was_made_in_a_detail(monkeypatch: pytest.MonkeyPatch):
    async def no_fetch(url, languages=None):
        return None

    monkeypatch.setattr(summarize_mod, "fetch_content", no_fetch)
    adapter = FakeLLMAdapter()
    adapter.queue_structured(length.BudgetedText(text="Summary.", additions=PAST_FLOOR))
    item = Item(id="1", title="T", source="s", url="https://example.org/1", body="Body text.")

    (out,) = await summarize_items([item], {"1": (None, None)}, ModelHandle(adapter))

    assert out.summary == "Summary."
    ((label, text),) = out.meta["details"]
    assert label == "Summary"
    assert text.startswith("From the feed's description (10 characters).")
    assert f"Past the {length.SUMMARY.floor}-character floor:" in text
    assert "- It ships Friday.\n  adds: When it lands." in text
    assert item.meta == {}  # the input item is left alone
    assert isinstance(out.meta["details"][0], Detail)
