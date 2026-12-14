# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""A run's errors reported to the inbox's ops channel."""

import logging

import aiohttp
import pytest
from yarl import URL

from push.ops import ErrorBuffer, report_errors

INBOX = "https://inbox.example"
OPS_URL = f"{INBOX}/ops"
CONFIG = {"inbox": {"url": INBOX, "token": "inb_test", "ops_channel": "ops"}}


@pytest.fixture
def buffer():
    errors = ErrorBuffer()
    logger = logging.getLogger("tests.ops")
    logger.addHandler(errors)
    yield errors, logger
    logger.removeHandler(errors)


def _posted(mock_http) -> list[dict]:
    return [c.kwargs["json"] for c in mock_http.requests.get(("POST", URL(OPS_URL)), [])]


async def test_errors_are_reported_as_one_error_message(mock_http, buffer):
    errors, logger = buffer
    logger.warning("not reported")
    logger.error("[world-news] Failed to post to inbox — state not saved")
    logger.error("Task failed: boom\nTraceback line")
    mock_http.post(OPS_URL, status=200, payload={"id": "a"})

    async with aiohttp.ClientSession() as session:
        await report_errors(session, CONFIG, errors, "2026-12-14 08:00")

    assert _posted(mock_http) == [
        {
            "title": "paperboy: 2 errors · 2026-12-14 08:00",
            "body": "- tests.ops: [world-news] Failed to post to inbox — state not saved\n"
            "- tests.ops: Task failed: boom",
            "source": "paperboy",
            "level": "error",
            "tags": {"project": ["paperboy"]},
        }
    ]


async def test_nothing_is_sent_without_errors_or_an_ops_channel(mock_http, buffer):
    errors, logger = buffer
    async with aiohttp.ClientSession() as session:
        await report_errors(session, CONFIG, errors, "run")
        logger.error("x")
        await report_errors(session, {"inbox": {"url": INBOX, "token": "t"}}, errors, "run")

    assert _posted(mock_http) == []


async def test_a_long_run_of_errors_is_capped(mock_http, buffer):
    errors, logger = buffer
    for i in range(60):
        logger.error("error %d", i)
    mock_http.post(OPS_URL, status=200, payload={"id": "a"})

    async with aiohttp.ClientSession() as session:
        await report_errors(session, CONFIG, errors, "run")

    (envelope,) = _posted(mock_http)
    assert envelope["title"] == "paperboy: 60 errors · run"
    assert envelope["body"].count("\n- ") == 50
    assert envelope["body"].endswith("… and 10 more (see the run log)")


async def test_an_unreachable_inbox_only_warns(mock_http, buffer, caplog):
    errors, logger = buffer
    logger.error("x")
    mock_http.post(OPS_URL, status=500, body="down")

    async with aiohttp.ClientSession() as session:
        await report_errors(session, CONFIG, errors, "run")

    assert "Could not report errors" in caplog.text
