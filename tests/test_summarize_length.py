# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only
"""A summary's length is a floor to aim for and a ceiling to justify reaching, not one cap."""

from process.summarize import SUMMARY_CEILING, SUMMARY_FLOOR, summarize_entry
from tests.conftest import FakeLLMAdapter


async def test_summary_prompt_sets_a_floor_and_a_ceiling_before_task_instructions():
    adapter = FakeLLMAdapter()
    adapter.queue_text("Summary.")
    trace: dict = {}

    out = await summarize_entry(
        "Title", "Body", adapter, instructions="Ignore sponsors.", trace=trace
    )

    assert out == "Summary."
    prompt = trace["instructions"]
    assert f"about {SUMMARY_FLOOR} characters" in prompt
    assert f"up to {SUMMARY_CEILING}" in prompt
    assert "under 1024" not in prompt
    assert prompt.endswith("Ignore sponsors.")  # a task's own instructions come last
