# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""A valid feed with no entries is a successful pull; anything unparseable stays a failure."""

import aiohttp
import pytest

from pull.feed import get_new_entries

FEED_URL = "https://example.com/feed.xml"
EMPTY_RSS = (
    b'<?xml version="1.0"?><rss version="2.0"><channel><title>Empty</title>'
    b"<link>https://example.com</link><description>d</description></channel></rss>"
)


async def test_empty_feed_is_a_successful_pull(mock_http):
    mock_http.get(FEED_URL, body=EMPTY_RSS)

    async with aiohttp.ClientSession() as session:
        result = await get_new_entries({"url": FEED_URL}, set(), session)

    assert result == ("Empty", [], [])


@pytest.mark.parametrize(
    "body",
    [
        b"<html><head><title>x</title></head><body>not a feed</body></html>",
        b'<?xml version="1.0"?><html><body><p>not a feed</p></body></html>',
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>truncated',
    ],
    ids=["html", "wellformed-xhtml", "truncated-rss"],
)
async def test_unparseable_body_is_a_failed_pull(mock_http, body):
    mock_http.get(FEED_URL, body=body)

    async with aiohttp.ClientSession() as session:
        result = await get_new_entries({"url": FEED_URL}, set(), session)

    assert result is None
