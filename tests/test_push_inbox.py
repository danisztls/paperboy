# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for the inbox push targets."""

import json
import re
from datetime import UTC, datetime

import aiohttp
import pytest
from yarl import URL

from config import validate_config
from pipeline import Citation, Detail, Item, MemoryParagraph, PushContext
from push.feedback import FEEDBACK_OFFER, SENT_FILE
from push.inbox import InboxDigestTarget, InboxError, InboxItemTarget, message_key, server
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
        failed = await InboxItemTarget().push(
            PushContext(items=items), _cfg(priority=2, level="warning"), session
        )

    assert failed == set()
    posts = _posts(mock_http)
    assert [p[0] for p in posts] == [
        {
            "title": "First",
            "source": "Feed A",
            "links": [{"url": "https://example.org/1"}],
            "time": "2026-12-13T04:00:00Z",
            "priority": 2,
            "level": "warning",
            "key": message_key("world-news", "1"),
            "tags": {"task": ["world-news"]},
            "feedback": FEEDBACK_OFFER,
        },
        {
            "title": "Second",
            "body": "Summary **two**",
            "source": "Feed B",
            "links": [{"url": "https://example.org/2"}],
            "time": "2026-12-13T05:00:00Z",
            "priority": 2,
            "level": "warning",
            "key": message_key("world-news", "2"),
            "tags": {"task": ["world-news"]},
            "feedback": FEEDBACK_OFFER,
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


def test_keys_are_stable_short_and_per_task():
    key = message_key("world-news", "https://example.org/1")
    assert key == message_key("world-news", "https://example.org/1")
    assert key != message_key("other-task", "https://example.org/1")
    assert len(key) <= 64


async def test_a_curated_item_carries_its_reason_and_a_url_less_one_is_keyed_by_id(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"}, repeat=True)
    items = [
        Item(
            id="1",
            title="Kept",
            source="s",
            url="https://example.org/1",
            filter_pass=True,
            filter_reason="Cats.",
        ),
        Item(id="2026-12-14", title="Report", source="s", body="Sunny."),
    ]
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(PushContext(items=items), _cfg(), session)

    kept, report = (p[0] for p in _posts(mock_http))
    assert "meta" not in kept and kept["details"] == [{"label": "Why", "text": "Cats."}]
    assert "meta" not in report and "details" not in report
    assert report["key"] == message_key("world-news", "2026-12-14")


async def test_the_global_inbox_block_comes_before_the_environment(mock_http, monkeypatch):
    monkeypatch.setenv("INBOX_URL", "https://wrong.example")
    monkeypatch.setenv("INBOX_TOKEN", "inb_env")
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"})
    cfg = {
        "name": "t",
        "push": [{"inbox": {"channel": "news"}}],
        "_global_inbox": {"url": INBOX, "token": "inb_global"},
    }
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(
            PushContext(items=[Item(id="1", title="x", source="s")]), cfg, session
        )

    assert _posts(mock_http)[0][1] == {"Authorization": "Bearer inb_global"}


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


async def test_a_digest_is_one_message_per_topic_with_its_citations(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"}, repeat=True)
    memory = [
        MemoryParagraph(
            text="Markets fell.",
            citations=[1],
            section="World Economy",
            topic="mkts",
            label="Markets",
        ),
        MemoryParagraph(text="Rates held.", citations=[2], topic="rates", label="Rates"),
        MemoryParagraph(text="  ", citations=[]),
    ]
    cite_map = {1: Citation("Reuters", "https://example.org/r"), 2: Citation("Wire", None)}
    async with aiohttp.ClientSession() as session:
        await InboxDigestTarget().push(
            PushContext(items=[], memory=memory, cite_map=cite_map),
            {**_cfg(), "pretty_name": "World News"},
            session,
        )

    first, second = (p[0] for p in _posts(mock_http))
    assert first["title"] == "Markets" and second["title"] == "Rates"
    assert first["body"] == "Markets fell. [Reuters](https://example.org/r)"
    assert second["body"] == "Rates held. [Wire]"
    assert first["source"] == second["source"] == "World News"  # the header is pretty_name
    # The section is a tag, and the topics after the first of a group inherit it.
    assert first["tags"] == second["tags"] == {"section": ["world-economy"]}
    assert "links" not in first
    date = datetime.now(UTC).astimezone().strftime("%Y-%m-%d")
    assert first["key"] == message_key("world-news", f"{date}:mkts")  # the key keeps the name
    assert second["key"] == message_key("world-news", f"{date}:rates")


async def test_a_topic_without_a_label_is_titled_by_the_date(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"})
    async with aiohttp.ClientSession() as session:
        await InboxDigestTarget().push(
            PushContext(items=[], memory=[MemoryParagraph(text="A.", citations=[])]),
            _cfg(),
            session,
        )
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", _posts(mock_http)[0][0]["title"])


async def test_a_refused_topic_raises_after_the_rest_are_tried(mock_http):
    mock_http.post(CHANNEL_URL, status=400, payload={"error": "no"})
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "b"})
    memory = [
        MemoryParagraph(text="A.", citations=[], topic="a", label="A"),
        MemoryParagraph(text="B.", citations=[], topic="b", label="B"),
    ]
    async with aiohttp.ClientSession() as session:
        with pytest.raises(InboxError):
            await InboxDigestTarget().push(PushContext(items=[], memory=memory), _cfg(), session)
    assert [p[0]["title"] for p in _posts(mock_http)] == ["A", "B"]


async def test_every_message_asks_for_feedback_and_logs_what_it_showed(mock_http, tmp_path):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"}, repeat=True)
    cfg = {**_cfg(), "_feedback_dir": tmp_path}  # no curate: summaries are judged too
    item = Item(
        id="u1",
        title="T",
        source="S",
        url="https://example.org/1",
        body="The summary.",
        summary="The summary.",
        filter_reason="why",
    )
    memory = [MemoryParagraph(text="A.", citations=[1], topic="a", label="A")]
    cite_map = {1: Citation("AP", "https://example.org/ap")}
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(PushContext(items=[item]), cfg, session)
        await InboxDigestTarget().push(
            PushContext(items=[], memory=memory, cite_map=cite_map), cfg, session
        )

    item_env, topic_env = (p[0] for p in _posts(mock_http))
    assert item_env["feedback"] == topic_env["feedback"] == FEEDBACK_OFFER
    sent = [json.loads(line) for line in (tmp_path / SENT_FILE).read_text().splitlines()]
    assert [s["key"] for s in sent] == [item_env["key"], topic_env["key"]]
    assert sent[0] | {"at": None} == {
        "at": None,
        "key": item_env["key"],
        "task": "world-news",
        "kind": "item",
        "id": "u1",
        "url": "https://example.org/1",
        "title": "T",
        "source": "S",
        "reason": "why",
        "body": "The summary.",
        "summarized": True,
        "details": [{"label": "Why", "text": "why"}],
    }
    assert sent[1]["kind"] == "topic" and sent[1]["topic"] == "a"
    assert sent[1]["urls"] == ["https://example.org/ap"]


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
    assert validate_config({"inbox": {"ops_channel": "ops"}, "tasks": [task]}) == []
    task["push"][1] = {"inbox": {"channel": "Bad Name", "priority": 9, "level": {"tone": "loud"}}}
    errors = validate_config({"inbox": {"ops_channel": "Ops!"}, "tasks": [task]})
    assert any("channel" in e and "push" in e for e in errors)
    assert any("priority" in e for e in errors)
    assert any("level" in e for e in errors)
    assert any("ops_channel" in e for e in errors)


async def test_an_item_sets_its_own_priority_level_and_fields(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"})
    fields = {f"k{i}": i for i in range(25)} | {"none": None, "list": [1], "long": "x" * 600}
    item = Item(
        id="1",
        title="Alert",
        source="s",
        filter_pass=True,
        filter_reason="Big move.",
        meta={"priority": 5, "level": "error", "fields": fields},
    )
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(
            PushContext(items=[item]), _cfg(priority=2, level="warning"), session
        )

    envelope = _posts(mock_http)[0][0]
    assert envelope["priority"] == 5 and envelope["level"] == "error"
    meta = envelope["meta"]
    assert len(meta) == 20 and meta["k0"] == 0 and meta["k19"] == 19
    assert "none" not in meta and "list" not in meta


async def test_a_digest_numbers_a_source_cited_twice_in_one_paragraph(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"})
    memory = [MemoryParagraph(text="A.", citations=[1, 2, 2, 3], label="A")]
    cite_map = {
        1: Citation("AP", "https://example.org/1"),
        2: Citation("AP", "https://example.org/2"),
        3: Citation("Wire", "https://example.org/3"),
    }
    async with aiohttp.ClientSession() as session:
        await InboxDigestTarget().push(
            PushContext(items=[], memory=memory, cite_map=cite_map), _cfg(), session
        )

    assert _posts(mock_http)[0][0]["body"] == (
        "A. [AP 1](https://example.org/1) [AP 2](https://example.org/2) [Wire](https://example.org/3)"
    )


async def test_tags_are_the_configured_ones_the_task_and_the_items_own(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"}, repeat=True)
    item_tags = {"": ["Vila Nova", "tech", "x" * 40], "topic": ["tech"]}
    item = Item(id="1", title="x", source="s", meta={"tags": item_tags})
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(
            PushContext(items=[item]), _cfg(tags=["tech", "daily"]), session
        )
        await InboxDigestTarget().push(
            PushContext(items=[], memory=[MemoryParagraph(text="A.", citations=[])]),
            _cfg(tags=["daily"]),
            session,
        )

    item_env, digest_env = (p[0] for p in _posts(mock_http))
    # Tags are lowercased; a tag repeats only in another group; `task` holds the task's name.
    assert item_env["tags"] == {
        "": ["tech", "daily", "vila-nova", "x" * 32],
        "task": ["world-news"],
        "topic": ["tech"],
    }
    assert list(item_env["tags"]) == ["", "task", "topic"]
    assert digest_env["tags"] == {"": ["daily"]}  # the task's name is already the topic's source


def test_config_checks_inbox_tags():
    def cfg(tags):
        task = {
            "name": "t",
            "pull": [{"feed": {"url": "https://example.org/feed"}}],
            "push": [{"inbox": {"channel": "news", "tags": tags}}],
        }
        return {"tasks": [task]}

    assert validate_config(cfg(["tech", "daily"])) == []
    assert validate_config(cfg(["two words"]))
    assert validate_config(cfg(["x" * 33]))
    assert validate_config(cfg([f"t{i}" for i in range(10)]))
    assert validate_config(cfg({"topic": ["web", "lang"], "project": ["svelte"]})) == []
    assert validate_config(cfg({"Topic": ["web"]}))
    assert validate_config(cfg({"topic": "web"}))
    assert validate_config(
        cfg({"a": [f"t{i}" for i in range(5)], "b": [f"t{i}" for i in range(5)]})
    )


async def test_an_item_links_its_url_then_its_own_links(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"})
    links = [
        {"url": "https://example.org/1", "label": "dup"},
        {"url": "ftp://example.org/x"},
        {"url": "https://a.example/s", "label": "a.example"},
        {"url": "https://b.example/s"},
        {"url": "https://c.example/s"},
    ]
    item = Item(id="1", title="x", source="s", url="https://example.org/1", meta={"links": links})
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(PushContext(items=[item]), _cfg(), session)

    assert _posts(mock_http)[0][0]["links"] == [
        {"url": "https://example.org/1"},
        {"url": "https://a.example/s", "label": "a.example"},
        {"url": "https://b.example/s"},
    ]


def test_research_links_are_its_most_cited_sources():
    from pull.research import cited_links

    text = (
        "A [[1](https://a.example/x)] and [[2](https://b.example/y)]. "
        "B [[2](https://b.example/y)] [3]."
    )
    assert cited_links(text) == [
        {"url": "https://b.example/y", "label": "b.example"},
        {"url": "https://a.example/x", "label": "a.example"},
    ]


async def test_an_item_sends_up_to_four_images_with_its_title_as_alt(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"}, repeat=True)
    photos = [f"https://img.example/{i}.jpg" for i in range(6)]
    items = [
        Item(id="1", title="Flat", source="s", image=photos[0], images=photos + ["/rel.jpg"]),
        Item(id="2", title="Video", source="s", image="https://img.example/v.jpg"),
        Item(id="3", title="Hidden", source="s", image=photos[0], meta={"skip_image": True}),
    ]
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(PushContext(items=items), _cfg(), session)

    flat, video, hidden = (p[0] for p in _posts(mock_http))
    assert flat["images"] == [{"url": u, "alt": "Flat"} for u in photos[:4]]
    assert video["images"] == [{"url": "https://img.example/v.jpg", "alt": "Video"}]
    assert "images" not in hidden


async def test_past_the_image_allowance_the_message_goes_without_images(mock_http, caplog):
    mock_http.post(CHANNEL_URL, status=429, payload={"error": "200 MB of images a day"})
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a", "warnings": ["w"]})
    item = Item(id="1", title="x", source="s", image="https://img.example/1.jpg")
    async with aiohttp.ClientSession() as session:
        failed = await InboxItemTarget().push(PushContext(items=[item]), _cfg(), session)

    assert failed == set()
    first, second = (p[0] for p in _posts(mock_http))
    assert "images" in first and "images" not in second
    assert "posting without them" in caplog.text


def test_http_inbox_url_is_upgraded_to_https(caplog):
    url, token = server({"url": "http://inbox.example/", "token": "inb_x"})
    assert (url, token) == ("https://inbox.example", "inb_x")
    assert "https://inbox.example" in caplog.text


async def test_details_follow_the_reason_and_fit_the_inbox(mock_http):
    mock_http.post(CHANNEL_URL, status=200, payload={"id": "a"}, repeat=True)
    big = "x" * (20 * 1024)
    item = Item(
        id="1",
        title="T",
        source="s",
        filter_pass=True,
        filter_reason="Passed.",
        meta={
            "details": [
                Detail("Summary\nof it", "From the feed.  \n"),
                Detail("Empty", "   "),
                Detail("Log", big),
                Detail("Trace", big),
                Detail("Fifth", "dropped: four at most"),
            ]
        },
    )
    memory = [
        MemoryParagraph(text="A.", citations=[], label="A", details=(Detail("Ledger", "New."),))
    ]
    async with aiohttp.ClientSession() as session:
        await InboxItemTarget().push(PushContext(items=[item]), _cfg(), session)
        await InboxDigestTarget().push(PushContext(items=[], memory=memory), _cfg(), session)

    item_env, topic_env = (p[0] for p in _posts(mock_http))
    details = item_env["details"]
    assert [d["label"] for d in details] == ["Why", "Summary of it", "Log", "Trace"]
    assert details[1]["text"] == "From the feed."
    assert details[2]["text"] == big
    assert sum(len(d["text"].encode()) for d in details) <= 32 * 1024
    assert details[3]["text"].endswith("…")
    assert topic_env["details"] == [{"label": "Ledger", "text": "New."}]
