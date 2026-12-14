# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""The push step shared by every task kind: primary target first, the rest best effort."""

import json

import aiohttp
import pytest
from yarl import URL

import push.discord
from config import validate_config
from pipeline import Item
from tasks import process_feed_task
from tasks.delivery import deliver_text, notify_targets
from tests.conftest import WEBHOOK_URL, load_fixture, make_ctx

FEED_URL = "https://feed.example/rss"
INBOX = "https://inbox.example"
CHANNEL_URL = f"{INBOX}/news"
INBOX_PUSH = {"inbox": {"channel": "news", "url": INBOX, "token": "inb_test"}}
DISCORD_PUSH = {"discord": {"webhook": WEBHOOK_URL}}
POST_1 = "https://example.com/posts/1"
POST_2 = "https://example.com/posts/2"


@pytest.fixture(autouse=True)
def _no_discord_pacing(monkeypatch):
    async def _instant(_seconds):
        return None

    monkeypatch.setattr(push.discord.asyncio, "sleep", _instant)


def _task(push: list[dict], *, kind: str | None = None) -> dict:
    cfg = {
        "name": "t",
        "pull": [{"feed": {"url": FEED_URL, "name": "Example"}}],
        "push": push,
        "ignore": {"image": True},
    }
    if kind:
        cfg["kind"] = kind
    return cfg


def _posted(mock_http, url: str) -> list[dict]:
    """JSON bodies POSTed to url: the inbox sends `json=`, Discord sends encoded `data=`."""
    calls = mock_http.requests.get(("POST", URL(url)), [])
    return [c.kwargs["json"] if "json" in c.kwargs else json.loads(c.kwargs["data"]) for c in calls]


def _seen(result: dict) -> set[str]:
    return {it["url"] for it in result["t"]["feeds"][FEED_URL]["items"]}


async def _run(cfg: dict) -> dict:
    async with aiohttp.ClientSession() as session:
        return await process_feed_task(cfg, {"tasks": {}}, make_ctx(session))


def test_notify_targets_keep_the_push_order():
    assert notify_targets(_task([{"file": "x.md"}, INBOX_PUSH, DISCORD_PUSH])) == [
        "inbox",
        "discord",
    ]
    assert notify_targets(_task([{"file": "x.md"}])) == []


async def test_an_inbox_only_task_posts_to_the_inbox(mock_http):
    mock_http.get(FEED_URL, body=load_fixture("feed_basic.xml"))
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"}, repeat=True)

    result = await _run(_task([INBOX_PUSH]))

    assert {p["links"][0]["url"] for p in _posted(mock_http, CHANNEL_URL)} == {POST_1, POST_2}
    assert _posted(mock_http, WEBHOOK_URL) == []
    assert _seen(result) == {POST_1, POST_2}


async def test_an_item_the_primary_inbox_refuses_is_retried_and_skips_the_rest(mock_http, tmp_path):
    """Oldest first: post 2 is refused, post 1 delivered. Discord and file only get post 1."""
    mock_http.get(FEED_URL, body=load_fixture("feed_basic.xml"))
    mock_http.post(CHANNEL_URL, status=400, payload={"error": "invalid message"})
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "b"})
    mock_http.post(WEBHOOK_URL, status=204, repeat=True)
    out = tmp_path / "out.jsonl"

    result = await _run(_task([INBOX_PUSH, DISCORD_PUSH, {"file": str(out)}]))

    assert _seen(result) == {POST_1}
    assert [p["embeds"][0]["url"] for p in _posted(mock_http, WEBHOOK_URL)] == [POST_1]
    assert [json.loads(line)["url"] for line in out.read_text().splitlines()] == [POST_1]


async def test_a_failing_secondary_inbox_does_not_hold_back_state(mock_http):
    mock_http.get(FEED_URL, body=load_fixture("feed_basic.xml"))
    mock_http.post(WEBHOOK_URL, status=204, repeat=True)
    mock_http.post(CHANNEL_URL, status=500, body="down", repeat=True)

    result = await _run(_task([DISCORD_PUSH, INBOX_PUSH]))

    assert len(_posted(mock_http, WEBHOOK_URL)) == 2
    assert _seen(result) == {POST_1, POST_2}


async def test_a_digest_the_primary_inbox_refuses_saves_no_state(mock_http, fake_adapter):
    mock_http.get(FEED_URL, body=load_fixture("feed_basic.xml"))
    mock_http.post(CHANNEL_URL, status=500, body="down", repeat=True)
    fake_adapter.queue_filter(
        items=[{"id": 0, "pass": True, "reason": "ok"}, {"id": 1, "pass": True, "reason": "ok"}],
        memory=[{"text": "Things happened.", "citations": [0]}],
    )
    cfg = {**_task([INBOX_PUSH], kind="digest"), "curate": {"criteria": "all"}, "summarize": False}

    async with aiohttp.ClientSession() as session:
        result = await process_feed_task(
            cfg, {"tasks": {}}, make_ctx(session, curate=fake_adapter, summarize=fake_adapter)
        )

    assert result == {}
    assert _posted(mock_http, CHANNEL_URL)


async def test_a_research_answer_the_inbox_refuses_still_saves_state(mock_http):
    mock_http.post(CHANNEL_URL, status=500, body="down")
    item = Item(id="q:2026-12-14T10:00:00+00:00", title="q", source="q", body="Answer.")
    async with aiohttp.ClientSession() as session:
        ctx = make_ctx(session)
        assert not await deliver_text(ctx, _task([INBOX_PUSH]), [item], "q")
        mock_http.post(CHANNEL_URL, status=500, body="down")
        assert await deliver_text(ctx, _task([INBOX_PUSH]), [item], "q", retry=False)


async def test_a_feeds_inbox_block_overrides_the_tasks_for_its_items(mock_http):
    mock_http.get(FEED_URL, body=load_fixture("feed_basic.xml"))
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"}, repeat=True)
    task = _task([{"inbox": {**INBOX_PUSH["inbox"], "priority": 2, "tags": {"topic": ["news"]}}}])
    task["pull"][0]["feed"]["inbox"] = {"priority": 4, "level": "warning", "tags": ["urgent"]}
    assert validate_config({"tasks": [task]}) == []

    await _run(task)

    for envelope in _posted(mock_http, CHANNEL_URL):
        assert envelope["priority"] == 4 and envelope["level"] == "warning"
        assert envelope["tags"] == {"topic": ["news"], "task": [task["name"]], "": ["urgent"]}
