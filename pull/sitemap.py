# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Read an XML sitemap as a feed: one entry per dated `<url>`.

A Google News sitemap (`<news:news>`) gives each URL its headline and publication
date. A plain sitemap gives only `<lastmod>`, and no title: the entry is titled from
its URL slug and marked `title_from_page`, so summarize can put the page's own title
in its place. A URL with no date is dropped, since nothing then tells a new page from
an archived one. Entries are shaped like feedparser's (`link`, `title`,
`published_parsed`), so `pull.feed` handles them as any feed entry.
"""

import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from urllib.parse import unquote, urlsplit

log = logging.getLogger(__name__)

_ROOT_RE = re.compile(rb"<(?:[\w-]+:)?(urlset|sitemapindex)\b")


def sitemap_kind(content: bytes) -> str | None:
    """`"urlset"` or `"sitemapindex"` when `content` is a sitemap, else None."""
    m = _ROOT_RE.search(content[:2048])
    return m.group(1).decode() if m else None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el: ET.Element, name: str) -> ET.Element | None:
    return next((c for c in el if _local(c.tag) == name), None)


def _text(el: ET.Element | None) -> str:
    return (el.text or "").strip() if el is not None else ""


def _date(text: str) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def slug_title(url: str) -> str:
    """`.../the-batch/issue-383/` → `Issue 383`."""
    slug = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    words = re.sub(r"\.\w+$", "", slug).replace("-", " ").replace("_", " ").strip()
    return words[:1].upper() + words[1:] if words else url


def parse_sitemap(content: bytes) -> list[dict] | None:
    """Entries of a `<urlset>`, newest first; None if it doesn't parse."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        log.warning("Failed to parse sitemap: %s", exc)
        return None
    entries = []
    for url_el in root:
        if _local(url_el.tag) != "url":
            continue
        link = _text(_child(url_el, "loc"))
        if not link:
            continue
        news = _child(url_el, "news")
        title = _text(_child(news, "title")) if news is not None else ""
        published = (
            _date(_text(_child(news, "publication_date"))) if news is not None else None
        ) or _date(_text(_child(url_el, "lastmod")))
        if published is None:
            continue
        entry = {
            "link": link,
            "title": title or slug_title(link),
            "published_parsed": published.timetuple(),
        }
        if not title:
            entry["title_from_page"] = True
        entries.append(entry)
    entries.sort(key=lambda e: e["published_parsed"], reverse=True)
    return entries
