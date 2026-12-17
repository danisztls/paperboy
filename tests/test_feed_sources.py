# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Feeds that aren't RSS: a sitemap (Google News or plain) and the Hacker News API become
the same feed entries, and summarize fills what they lack (a post's own text, a page title)."""

from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from yarl import URL

import process.summarize as summarize_mod
from config import get_feeds, validate_config
from constants import BROWSER_USER_AGENT, USER_AGENT
from pipeline import Item
from process import length
from process.summarize import summarize_items
from providers.llm.base import ModelHandle
from pull.feed import get_new_entries
from pull.hackernews import api_url
from tests.conftest import FakeLLMAdapter

SITEMAP_URL = "https://news.example.com/news-sitemap.xml"


def _iso(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


async def _pull(mock_http, url: str, body: bytes | str, cfg: dict | None = None, **kw):
    mock_http.get(url, body=body, **kw)
    async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as session:
        return await get_new_entries({"url": url, **(cfg or {})}, set(), session)


async def test_a_news_sitemap_gives_headlines_and_dates_oldest_first(mock_http):
    body = f"""<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
        xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
  <url><loc>https://news.example.com/article/b</loc><news:news>
    <news:publication_date>{_iso(0.1)}</news:publication_date><news:title>Second</news:title>
  </news:news></url>
  <url><loc>https://news.example.com/article/a</loc><news:news>
    <news:publication_date>{_iso(0.5)}</news:publication_date><news:title>First</news:title>
  </news:news></url>
  <url><loc>https://news.example.com/article/old</loc><news:news>
    <news:publication_date>{_iso(30)}</news:publication_date><news:title>Old</news:title>
  </news:news></url>
</urlset>"""

    _title, current, new = await _pull(mock_http, SITEMAP_URL, body)

    assert [i.title for i in new] == ["First", "Second"]
    assert [c["title"] for c in current] == ["Second", "First"]  # past the max age: gone
    assert all(i.published and "title_from_page" not in i.meta for i in new)
    sent = mock_http.requests[("GET", URL(SITEMAP_URL))][0].kwargs["headers"]
    assert sent["User-Agent"] == BROWSER_USER_AGENT


async def test_a_plain_sitemap_keeps_the_matching_dated_urls_titled_from_their_slug(mock_http):
    body = f"""<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://site.example/letters/issue-383/</loc><lastmod>{_iso(1)}</lastmod></url>
  <url><loc>https://site.example/about</loc><lastmod>{_iso(1)}</lastmod></url>
  <url><loc>https://site.example/letters/issue-384</loc></url>
</urlset>"""

    _title, _current, new = await _pull(
        mock_http, "https://site.example/sitemap.xml", body, {"match": r"/letters/issue-\d+"}
    )

    (item,) = new  # /about doesn't match; the undated issue can't be told from the archive
    assert item.title == "Issue 383" and item.meta["title_from_page"] is True


async def test_a_sitemap_index_is_a_failed_pull(mock_http):
    body = b'<?xml version="1.0"?><sitemapindex><sitemap><loc>x</loc></sitemap></sitemapindex>'
    assert await _pull(mock_http, SITEMAP_URL, body) is None


async def test_hacker_news_stories_link_their_discussion_and_a_text_post_is_its_own_body(
    mock_http,
):
    now = int(datetime.now(UTC).timestamp())
    hits = {
        "hits": [
            {"objectID": "2", "title": "Ask HN: Why?", "url": None, "story_text": "<p>Because.</p>",
             "created_at_i": now - 60},
            {"objectID": "1", "title": "A tool", "url": "https://tool.example/", "created_at_i": now - 600},
        ]
    }  # fmt: skip
    url = api_url(20)

    title, _current, (link_post, text_post) = await _pull(mock_http, url, b"", payload=hits)

    assert title == "Hacker News"
    assert link_post.url == "https://tool.example/"
    assert link_post.meta["links"] == [
        {"url": "https://news.ycombinator.com/item?id=1", "label": "Comments"}
    ]
    assert text_post.url == "https://news.ycombinator.com/item?id=2"
    assert text_post.body == "Because." and text_post.meta == {"body_is_content": True}
    ((call,),) = mock_http.requests.values()
    sent = call.kwargs["headers"]
    assert sent["User-Agent"] == USER_AGENT  # the API gets paperboy's own agent, not a browser's


async def test_summarize_reads_a_text_post_itself_and_titles_a_slug_from_the_page(
    monkeypatch: pytest.MonkeyPatch,
):
    fetched: list[str] = []

    async def fetch_with_title(url, languages=None):
        fetched.append(url)
        return "Issue text.", "Real headline", None, False

    async def no_plain_fetch(url, languages=None):
        raise AssertionError("a text post is not fetched")

    monkeypatch.setattr(summarize_mod, "fetch_content_with_title", fetch_with_title)
    monkeypatch.setattr(summarize_mod, "fetch_content", no_plain_fetch)
    adapter = FakeLLMAdapter()
    adapter.queue_structured(length.BudgetedText(text="S1."))
    adapter.queue_structured(length.BudgetedText(text="S2."))
    post = Item(
        id="p",
        title="Ask HN",
        source="HN",
        url="https://hn.example/2",
        body="Post text.",
        meta={"body_is_content": True},
    )
    issue = Item(id="i", title="Issue 383", source="B", url="https://b.example/issue-383",
                 meta={"title_from_page": True})  # fmt: skip

    out = await summarize_items([post, issue], {"p": (None, None), "i": (None, None)},
                                ModelHandle(adapter))  # fmt: skip

    assert fetched == ["https://b.example/issue-383"]
    assert out[0].title == "Ask HN" and out[0].summary
    assert out[1].title == "Real headline"
    assert any("Post text." in c["prompt"] for c in adapter.structured_calls)


def _task(pull: list) -> dict:
    return {"tasks": [{"name": "t", "pull": pull, "push": [{"inbox": {"channel": "c"}}]}]}


def test_hackernews_is_sugar_over_a_feed_and_match_must_be_a_regex():
    hn = {"hackernews": {"points": 50, "period": "1h"}}
    assert validate_config(_task([hn])) == []

    (feed,) = get_feeds(_task([hn])["tasks"][0])
    assert feed == {"name": "Hacker News", "url": api_url(50), "period": "1h"}
    errors = validate_config(_task([{"feed": {"url": "https://x.example/s.xml", "match": "("}}]))
    assert any("invalid regex" in e for e in errors)
