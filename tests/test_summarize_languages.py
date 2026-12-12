# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only
"""`summarize.languages` resolves feed → task → global into `languages_by_id`."""

from __future__ import annotations

import pytest

import tasks.feeds as feeds
from pipeline import Item
from tests.conftest import make_ctx


async def test_summarize_languages_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    async def fake_summarize_items(items, cfg_by_id, handle, **kw):
        seen.update(kw["languages_by_id"])
        return items

    monkeypatch.setattr(feeds, "summarize_items", fake_summarize_items)
    feed_cfgs = [
        {"url": "a", "summarize": {"languages": ["ja"]}},  # feed wins
        {"url": "b"},  # inherits task
        {"url": "c", "summarize": True},  # bool form → inherits task
    ]
    items = {u: [Item(id=u, title=u, source=u, url=f"https://{u}")] for u in "abc"}
    all_items = [it for its in items.values() for it in its]
    ctx = make_ctx(None, config={"summarize": {"languages": ["en"]}})

    await feeds._summarize_stage(
        all_items, items, feed_cfgs, dict.fromkeys("abc", object()), ctx, {"languages": ["pt"]}
    )
    assert seen == {"a": ["ja"], "b": ["pt"], "c": ["pt"]}

    seen.clear()
    await feeds._summarize_stage(
        all_items, items, feed_cfgs, dict.fromkeys("abc", object()), ctx, True
    )
    assert seen == {"a": ["ja"], "b": ["en"], "c": ["en"]}
