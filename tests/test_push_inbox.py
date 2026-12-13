# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for the inbox push targets."""

import json
from datetime import UTC, datetime

import aiohttp
from yarl import URL

from config import validate_config
from pipeline import Citation, Item, MemoryParagraph, PushContext
from push.inbox import InboxDigestTarget, InboxItemTarget
from tests.conftest import WEBHOOK_URL

INBOX = "https://inbox.example"
CHANNEL_URL = f"{INBOX}/news"


def _cfg(**inbox) -> dict:
    return {
        "name": "world-news",
        "push": [{"inbox": {"channel": "news", "url": INBOX, "token": "inb_test", **inbox}}],
    }


def _posts(mock_http) -> list[dict]:
    calls = mock_http.requests.get(("POST", URL(CHANNEL_URL)), [])
    return [(json.loads(json.dumps(c.kwargs["json"])), c.kwargs["headers"]) for c in calls]


async def test_each_item_is_one_message_oldest_first(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"}, repeat=True)
    items = [
        Item(
            id="2",
            title="Second",
            source="Feed B",
            url="https://example.org/2",
            body="Summary **two**",
            published=datetime(2026, 12, 13, 5, tzinfo=UTC),
        ),
        Item(
            id="1",
            title="First",
            source="Feed A",
            url="https://example.org/1",
            published=datetime(2026, 12, 13, 4, tzinfo=UTC),
        ),
    ]
    async with aiohttp.ClientSession() as session:
        failed = await InboxItemTarget().push(PushContext(items=items), _cfg(priority=2), session)

    assert failed == set()
    posts = _posts(mock_http)
    assert [p[0] for p in posts] == [
        {
            "title": "First",
            "source": "Feed A",
            "links": [{"url": "https://example.org/1"}],
            "time": "2026-12-13T04:00:00Z",
            "priority": 2,
        },
        {
            "title": "Second",
            "body": "Summary **two**",
            "source": "Feed B",
            "links": [{"url": "https://example.org/2"}],
            "time": "2026-12-13T05:00:00Z",
            "priority": 2,
        },
    ]
    assert posts[0][1] == {"Authorization": "Bearer inb_test"}


async def test_long_fields_are_cut_to_the_inbox_limits(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"})
    item = Item(id="1", title="t" * 400, source="s", body="é" * 40_000)
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(PushContext(items=[item]), _cfg(), session)

    envelope = _posts(mock_http)[0][0]
    assert len(envelope["title"]) == 250
    assert len(envelope["body"].encode()) <= 32 * 1024


async def test_a_refused_item_is_reported_and_the_rest_still_post(mock_http):
    mock_http.post(CHANNEL_URL, status=400, payload={"error": "invalid message", "problems": ["x"]})
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "b"})
    items = [
        Item(
            id="1",
            title="Bad",
            source="s",
            url="https://example.org/bad",
            published=datetime(2026, 1, 1, tzinfo=UTC),
        ),
        Item(
            id="2",
            title="Good",
            source="s",
            url="https://example.org/good",
            published=datetime(2026, 1, 2, tzinfo=UTC),
        ),
    ]
    async with aiohttp.ClientSession() as session:
        failed = await InboxItemTarget().push(PushContext(items=items), _cfg(), session)

    assert failed == {"https://example.org/bad"}
    assert len(_posts(mock_http)) == 2


async def test_url_and_token_fall_back_to_the_environment(mock_http, monkeypatch):
    monkeypatch.setenv("INBOX_URL", INBOX + "/")
    monkeypatch.setenv("INBOX_TOKEN", "inb_env")
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"})
    cfg = {"name": "t", "push": [{"inbox": {"channel": "news"}}]}
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(
            PushContext(items=[Item(id="1", title="x", source="s")]), cfg, session
        )

    assert _posts(mock_http)[0][1] == {"Authorization": "Bearer inb_env"}


async def test_a_digest_is_one_message_with_its_citations(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"})
    memory = [
        MemoryParagraph(text="Markets fell.", citations=[1], section="Economy"),
        MemoryParagraph(text="Rates held.", citations=[2]),
        MemoryParagraph(text="  ", citations=[]),
    ]
    cite_map = {1: Citation("Reuters", "https://example.org/r"), 2: Citation("Wire", None)}
    async with aiohttp.ClientSession() as session:
        await InboxDigestTarget().push(
            PushContext(items=[], memory=memory, cite_map=cite_map), _cfg(), session
        )

    envelope = _posts(mock_http)[0][0]
    assert envelope["title"].startswith("world-news · ")
    assert envelope["source"] == "world-news"
    assert (
        envelope["body"]
        == "### Economy\n\nMarkets fell. [Reuters](https://example.org/r)\n\nRates held. [Wire]"
    )


def test_config_accepts_an_inbox_block_and_checks_it():
    task = {
        "name": "t",
        "pull": [{"feed": {"url": "https://example.org/feed"}}],
        "push": [
            {"discord": {"webhook": WEBHOOK_URL}},
            {"inbox": {"channel": "news", "priority": 2}},
        ],
    }
    assert validate_config({"tasks": [task]}) == []
    task["push"][1] = {"inbox": {"channel": "Bad Name", "priority": 9}}
    errors = validate_config({"tasks": [task]})
    assert any("channel" in e for e in errors)
    assert any("priority" in e for e in errors)
