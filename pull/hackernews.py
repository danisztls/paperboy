# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Hacker News stories from the Algolia HN Search API, as feed entries.

`hackernews: {points}` is sugar over `feed` (`config.values`): its URL asks Algolia
for the newest stories with at least `points` votes, so a story shows up once it
crosses the bar. A link post's entry links to the article; a post without one (Ask HN
and the like) links to its discussion and carries its own text as the body, marked
`body_is_content` so summarize reads that text instead of fetching the page. Every
entry has the discussion as `comments`.
"""

import json
import logging
from datetime import UTC, datetime

log = logging.getLogger(__name__)

API_URL = "https://hn.algolia.com/api/v1/search_by_date"
ITEM_URL = "https://news.ycombinator.com/item?id={}"
PAGE_SIZE = 100


def api_url(points: int) -> str:
    return f"{API_URL}?tags=story&numericFilters=points%3E%3D{points}&hitsPerPage={PAGE_SIZE}"


def is_hackernews_url(url: str) -> bool:
    return url.startswith(API_URL)


def parse_hits(content: bytes) -> list[dict] | None:
    """Entries for the stories in an Algolia search response; None if it isn't one."""
    try:
        hits = json.loads(content)["hits"]
    except (ValueError, KeyError, TypeError) as exc:
        log.warning("Failed to parse Hacker News response: %s", exc)
        return None
    entries = []
    for hit in hits:
        story_id, title = hit.get("objectID"), hit.get("title")
        if not story_id or not title:
            continue
        discussion = ITEM_URL.format(story_id)
        entry = {"link": hit.get("url") or discussion, "title": title, "comments": discussion}
        if created := hit.get("created_at_i"):
            entry["published_parsed"] = datetime.fromtimestamp(created, UTC).timetuple()
        if not hit.get("url"):
            entry["summary"] = hit.get("story_text") or ""
            entry["body_is_content"] = True
        entries.append(entry)
    return entries
