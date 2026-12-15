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

    (envelope,) = _posted(mock_http)
    assert envelope | {"details": None} == {
        "title": "paperboy: 2 errors · 2026-12-14 08:00",
        "body": "- tests.ops: [world-news] Failed to post to inbox — state not saved\n"
        "- tests.ops: Task failed: boom",
        "source": "paperboy",
        "level": "error",
        "tags": {"project": ["paperboy"]},
        "details": None,
    }


async def test_details_hold_each_error_in_full_and_what_was_logged_before_it(
    mock_http, buffer, tmp_path
):
    errors, logger = buffer
    logger.setLevel(logging.DEBUG)
    logger.debug("fetching feed")
    logger.warning("slow answer")
    try:
        raise ValueError("bad feed")
    except ValueError:
        logger.exception("Task failed")
    logger.error("second")
    mock_http.post(OPS_URL, status=200, payload={"id": "a"})

    async with aiohttp.ClientSession() as session:
        await report_errors(session, CONFIG, errors, "run", tmp_path / "run.log")

    full, before, run_log = _posted(mock_http)[0]["details"]
    assert full["label"] == "Errors in full"
    assert full["text"].startswith("tests.ops: Task failed\nTraceback (most recent call last):")
    assert "ValueError: bad feed" in full["text"] and full["text"].endswith("tests.ops: second")
    assert before["label"] == "Logged before each"
    first, second = before["text"].split("\n\n")
    assert first.splitlines()[0] == "Before tests.ops: Task failed:"
    assert "DEBUG tests.ops: fetching feed" in first and "WARNING tests.ops: slow answer" in first
    assert second == "Before tests.ops: second:\n(nothing logged)"  # the first error took them
    assert run_log == {"label": "Run log", "text": str(tmp_path / "run.log")}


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
