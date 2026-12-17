# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

import asyncio
import logging
import re
from datetime import UTC, datetime

import aiohttp
import feedparser
from bs4 import BeautifulSoup

from constants import BROWSER_USER_AGENT
from pipeline import Item, PullResult, Source
from process.filter_heuristic import apply_regex, regex_links, url_filtered
from pull.hackernews import is_hackernews_url, parse_hits
from pull.sitemap import parse_sitemap, sitemap_kind

DEFAULT_ENTRY_MAX_AGE_SECONDS = 7 * 86400

# YouTube feeds surface Shorts as /shorts/<id> links (regular videos are /watch?v=).
_YT_SHORTS = "/shorts/"
# Regular YouTube videos; livestreams (live, upcoming, or VODs of past streams) share
# this URL shape and carry no flag in the feed — only the watch page marks them.
_YT_WATCH_RE = re.compile(r"https?://(?:www\.|m\.)?youtube\.com/watch\b")
_LIVESTREAM_FETCH_TIMEOUT = 10.0

log = logging.getLogger(__name__)


_MD_ESCAPE_RE = re.compile(r"(?m)(^[>#]+|[*_`~])")
_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)


def _entry_title(entry) -> str:
    title = entry.get("title") or (entry.get("title_detail") or {}).get("value") or ""
    m = _CDATA_RE.search(title)
    return m.group(1).strip() if m else title.strip()


def _escape_markdown(text: str) -> str:
    return _MD_ESCAPE_RE.sub(r"\\\1", text)


def _entry_image(entry) -> str | None:
    for thumb in entry.get("media_thumbnail", []):
        url = thumb.get("url", "")
        if url:
            return url
    for media in entry.get("media_content", []):
        if media.get("medium") == "image" or media.get("type", "").startswith("image/"):
            url = media.get("url", "")
            if url:
                return url
    for enc in entry.get("enclosures", []):
        if enc.get("type", "").startswith("image/"):
            url = enc.get("url", "")
            if url:
                return url
    for link in entry.get("links", []):
        if link.get("rel") == "enclosure" and link.get("type", "").startswith("image/"):
            href = link.get("href", "")
            if href:
                return href
    return None


async def _is_livestream(url: str, session: aiohttp.ClientSession) -> bool:
    """Return True if `url` is a YouTube livestream (live, upcoming, or a past VOD).

    The feed carries no live flag; the authoritative signal is `"isLiveContent":true`
    in the watch-page HTML. vascod can't serve this (it routes YouTube URLs to its
    transcript adapter), so we fetch the page directly with the shared session.
    Fail-open: any non-watch URL, fetch error, or non-200 returns False so a transient
    failure posts the video rather than silently dropping a real one.
    """
    if not _YT_WATCH_RE.match(url):
        return False
    try:
        async with session.get(
            url,
            headers={"User-Agent": BROWSER_USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            timeout=aiohttp.ClientTimeout(total=_LIVESTREAM_FETCH_TIMEOUT),
        ) as resp:
            if resp.status >= 400:
                return False
            text = await resp.text()
    except (TimeoutError, aiohttp.ClientError) as exc:
        log.debug("Livestream check failed for %s: %s", url[:120], exc)
        return False
    return '"isLiveContent":true' in text


async def _live_url_set(urls: list[str], session: aiohttp.ClientSession) -> set[str]:
    """Concurrently resolve which of `urls` are YouTube livestreams. Non-watch URLs skipped."""
    watch_urls = [u for u in urls if _YT_WATCH_RE.match(u)]
    if not watch_urls:
        return set()
    results = await asyncio.gather(*(_is_livestream(u, session) for u in watch_urls))
    return {u for u, live in zip(watch_urls, results) if live}


async def _parse(url: str, content: bytes) -> tuple[str | None, list] | None:
    """`(document title, entries)` of a fetched feed, HN response or sitemap; None if unparseable.

    Entries are feedparser's, or dicts of the same shape from `pull.hackernews` and
    `pull.sitemap`.
    """
    if is_hackernews_url(url):
        entries = parse_hits(content)
        return None if entries is None else ("Hacker News", entries)
    kind = sitemap_kind(content)
    if kind == "sitemapindex":
        log.warning("%s is a sitemap index: point the feed at one of its sitemaps", url)
        return None
    if kind == "urlset":
        entries = await asyncio.to_thread(parse_sitemap, content)
        return None if entries is None else (None, entries)
    parsed = await asyncio.to_thread(
        feedparser.parse, content, response_headers={"content-location": url}
    )
    # We parse bytes without a Content-Type header, so feedparser flags NonXMLContentType on
    # every feed. Only a recognized feed format with no other error is a valid empty feed.
    is_empty_feed = parsed.get("version") and isinstance(
        parsed.get("bozo_exception"), feedparser.NonXMLContentType
    )
    if parsed.bozo and not parsed.entries and not is_empty_feed:
        log.warning("Failed to parse feed %s: %s", url, parsed.bozo_exception)
        return None
    return getattr(parsed.feed, "title", None), parsed.entries


_ENTRY_FLAGS = ("body_is_content", "title_from_page")


def _entry_meta(entry, links: list[dict]) -> dict:
    meta: dict = {"links": links} if links else {}
    meta.update({flag: True for flag in _ENTRY_FLAGS if entry.get(flag)})
    return meta


async def get_new_entries(
    feed_cfg: dict,
    seen: set[str],
    session: aiohttp.ClientSession,
    filter_log: dict | None = None,
    *,
    max_age_seconds: int = DEFAULT_ENTRY_MAX_AGE_SECONDS,
) -> tuple[str, list[dict], list[Item]] | None:
    """Fetch feed, return (feed_title, current_items, new_entries) or None on failure.

    feed_title: resolved display name of the feed (cfg name → feed title → url).
    current_items: all entries currently in the feed (url/title/source_date dicts, for state).
    new_entries: fully enriched Item list for unseen entries, chronological order.
    Returns None if the feed could not be parsed so callers skip the state write.
    """
    url = feed_cfg["url"]
    log.debug("Fetching feed: %s", url)
    # The HN API is no site turning machines away: it gets the session's own agent.
    headers = {} if is_hackernews_url(url) else {"User-Agent": BROWSER_USER_AGENT}
    try:
        async with session.get(url, headers=headers) as resp:
            if resp.status >= 400:
                log.warning("Feed fetch failed %s: HTTP %d", url, resp.status)
                return None
            content = await resp.read()
    except aiohttp.ClientError as exc:
        log.warning("Feed fetch error %s: %s", url, exc)
        return None
    parsed = await _parse(url, content)
    if parsed is None:
        return None
    doc_title, entries = parsed

    feed_title = feed_cfg.get("name") or doc_title or url
    log.debug("[%s] Total entries in feed: %d", feed_title, len(entries))

    current_items = []
    unseen_raw = []

    title_transform = feed_cfg.get("title")
    description_transform = feed_cfg.get("description")

    ignore = feed_cfg.get("ignore") or {}
    ignore_description = bool(ignore.get("description"))

    skip = feed_cfg.get("skip") or {}
    skip_url_contains = skip.get("url_contains")
    skip_shorts = bool(skip.get("shorts"))
    skip_livestreams = bool(skip.get("livestreams"))
    match = feed_cfg.get("match")

    now = datetime.now(UTC)
    _new_eligible = 0
    for entry in entries:
        eid = entry.get("link")
        if not eid or (match and not re.search(match, eid)):
            continue
        pt = entry.get("published_parsed") or entry.get("updated_parsed")
        published = datetime(*pt[:6], tzinfo=UTC) if pt else None
        if published and (now - published).total_seconds() > max_age_seconds:
            log.debug("[%s] Skipping old entry (%s): %s", feed_title, published.date(), eid[:80])
            continue
        ci = {"url": entry.get("link", ""), "title": _entry_title(entry)}
        if published:
            ci["source_date"] = published.isoformat()
        current_items.append(ci)
        if eid not in seen:
            _new_eligible += 1
            if url_filtered(eid, skip_url_contains):
                log.debug("[%s] URL-filtered: %s", feed_title, eid[:120])
                if filter_log is not None:
                    filter_log["url_excluded"].append({"url": eid})
            elif skip_shorts and _YT_SHORTS in eid:
                log.debug("[%s] Skipping YouTube short: %s", feed_title, eid[:120])
                if filter_log is not None:
                    filter_log["shorts_excluded"].append({"url": eid})
            else:
                unseen_raw.append((eid, entry))
                log.debug("[%s] New entry: %s", feed_title, eid[:120])

    if filter_log is not None:
        filter_log["total_in_feed"] = len(current_items)
        filter_log["new_eligible"] = _new_eligible

    log.debug("[%s] New entries to post: %d", feed_title, len(unseen_raw))

    ordered = list(reversed(unseen_raw))

    # Livestream check is last and only on survivors: it costs one watch-page fetch
    # per entry, whereas the url/shorts filters above are free.
    live_ids: set[str] = set()
    if skip_livestreams and ordered:
        live_ids = await _live_url_set([eid for eid, _ in ordered], session)

    new_entries: list[Item] = []
    for eid, entry in ordered:
        if eid in live_ids:
            log.debug("[%s] Skipping livestream: %s", feed_title, eid[:120])
            if filter_log is not None:
                filter_log["livestream_excluded"].append({"url": eid})
            continue
        link = entry.get("link", "")
        raw_desc = (
            entry.get("summary")
            or entry.get("description")
            or next((c.get("value", "") for c in entry.get("content", [])), "")
            or ""
        )
        body_soup = BeautifulSoup(raw_desc, "html.parser")
        body = body_soup.get_text().strip()
        links = regex_links(description_transform, body)
        if (comments := entry.get("comments")) and comments != link:
            links.insert(0, {"url": comments, "label": "Comments"})
        if ignore_description or description_transform:
            _orig_body = body
            body = "" if ignore_description else apply_regex(description_transform, body)
            if filter_log is not None and body != _orig_body:
                filter_log["description_transforms"].append(
                    {"id": eid, "before": _orig_body[:300], "after": body[:300]}
                )
        body = "\n".join(line for line in body.splitlines() if line.strip())
        body = _escape_markdown(body)

        pt = entry.get("published_parsed") or entry.get("updated_parsed")
        published = datetime(*pt[:6], tzinfo=UTC) if pt else None

        title = _entry_title(entry) or "(no title)"
        links += regex_links(title_transform, title)
        if title_transform:
            _orig_title = title
            title = apply_regex(title_transform, title)
            if filter_log is not None and title != _orig_title:
                filter_log["title_transforms"].append(
                    {"id": eid, "before": _orig_title, "after": title}
                )

        new_entries.append(
            Item(
                id=eid,
                title=title,
                source=feed_title,
                url=link,
                body=body,
                image=_entry_image(entry),
                published=published,
                meta=_entry_meta(entry, links),
            )
        )

    return feed_title, current_items, new_entries


class RSSSource(Source):
    """Pulls items from an RSS/Atom feed."""

    def __init__(self, max_age_seconds: int = DEFAULT_ENTRY_MAX_AGE_SECONDS) -> None:
        self._max_age_seconds = max_age_seconds

    async def pull(
        self,
        cfg: dict,
        seen: set[str],
        session,
        *,
        filter_log: dict | None = None,
    ) -> PullResult | None:
        result = await get_new_entries(
            cfg, seen, session, filter_log=filter_log, max_age_seconds=self._max_age_seconds
        )
        if result is None:
            return None
        feed_title, current_items, new_items = result
        return PullResult(new_items=new_items, current_items=current_items, name=feed_title)
