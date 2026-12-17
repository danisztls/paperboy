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


async def test_summary_language_falls_back_to_the_curate_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The template said summaries fell back to curate.language; the code mirrored the source,
    so a PT-BR task's English items got English summaries its PT-BR ledger topics couldn't match."""
    seen: dict = {}

    async def fake_summarize_items(items, cfg_by_id, handle, **kw):
        seen.update({k: lang for k, (lang, _) in cfg_by_id.items()})
        return items

    monkeypatch.setattr(feeds, "summarize_items", fake_summarize_items)
    feed_cfgs = [
        {"url": "a", "summarize": {"language": "JA"}},  # feed wins
        {"url": "b", "summarize": {"instructions": "x"}},  # a dict without language inherits
        {"url": "c"},
    ]
    items = {u: [Item(id=u, title=u, source=u, url=f"https://{u}")] for u in "abc"}
    all_items = [it for its in items.values() for it in its]
    fetched = dict.fromkeys("abc", object())
    ctx = make_ctx(None, config={})

    await feeds._summarize_stage(all_items, items, feed_cfgs, fetched, ctx, True, "PT-BR")
    assert seen == {"a": "JA", "b": "PT-BR", "c": "PT-BR"}

    await feeds._summarize_stage(all_items, items, feed_cfgs, fetched, ctx, {"language": "ES"})
    assert seen == {"a": "JA", "b": "ES", "c": "ES"}

    await feeds._summarize_stage(all_items, items, feed_cfgs, fetched, ctx, True)
    assert seen["c"] is None  # no curate language: the summary mirrors the source

    assert feeds._explicit_curate_language({"language": "PT-BR"}, {}) == "PT-BR"
    assert (
        feeds._explicit_curate_language({"criteria": "c"}, {"curate": {"language": "PT-BR"}})
        == "PT-BR"
    )
    assert (
        feeds._explicit_curate_language({"criteria": "c"}, {}) is None
    )  # the EN-US default doesn't count
    assert feeds._explicit_curate_language(None, {"curate": {"language": "PT-BR"}}) is None
