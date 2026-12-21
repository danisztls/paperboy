# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""A run's errors reported to the inbox's ops channel."""

import json
import logging
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from yarl import URL

from push.inbox import InboxError
from push.ops import ErrorBuffer, report_errors, triage
from transient import TRANSIENT, is_transient, transient_status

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


# --- Transient errors wait until they persist ---

T0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def test_network_failures_are_transient_and_keyed_by_what_failed(buffer):
    errors, logger = buffer
    logger.error("Feed fetch failed for %s: %r", "https://a.example/feed", TimeoutError())
    conn = aiohttp.ClientConnectionError("dns")
    logger.error("Feed fetch failed for %s: %r", "https://a.example/feed", conn)
    logger.error("Feed fetch failed for %s: %r", "https://b.example/feed", ValueError("bad xml"))
    logger.error("no history", extra=TRANSIENT)
    logging.getLogger("yfinance").handle(
        logging.LogRecord("yfinance", logging.ERROR, "", 0, "$X: possibly delisted", (), None)
    )
    try:
        try:
            raise ConnectionResetError
        except ConnectionResetError as exc:
            raise RuntimeError("wrapped") from exc
    except RuntimeError:
        logger.exception("Task failed")

    a1, a2, b, history, task = errors.errors
    assert [e.transient for e in (a1, a2, b, history, task)] == [True, True, False, True, True]
    assert a1.key == a2.key == "tests.ops: Feed fetch failed for https://a.example/feed: '…'"
    assert b.key != a1.key
    assert a1.line == "tests.ops: Feed fetch failed for https://a.example/feed: TimeoutError()"


def test_http_statuses_worth_retrying():
    assert [transient_status(s) for s in (429, 500, 503, 404, 401, None)] == [
        True,
        True,
        True,
        False,
        False,
        False,
    ]
    assert is_transient(InboxError("x", 502)) and not is_transient(InboxError("x", 400))


def _run(errors: ErrorBuffer, logger, streaks: dict, now: datetime, *keys: str) -> list[str]:
    errors.errors.clear()
    for key in keys:
        logger.error("Feed fetch failed for %s: %r", key, TimeoutError())
    return [e.line for e in triage(errors.errors, streaks, now)]


def test_a_transient_failure_is_reported_once_it_persists_then_daily(buffer):
    errors, logger = buffer
    streaks: dict = {}
    every_30m = [T0 + timedelta(minutes=30 * i) for i in range(62)]
    reported = {now: _run(errors, logger, streaks, now, "a") for now in every_30m}

    days = [now for now, lines in reported.items() if lines]
    assert days == [T0 + timedelta(hours=6), T0 + timedelta(hours=30)]
    (line,) = reported[T0 + timedelta(hours=6)]
    assert line.endswith(f"(failing since {T0.astimezone():%a %d %b %H:%M}, 13 runs)")


def test_a_daily_feed_failing_every_day_is_reported_on_the_third(buffer):
    errors, logger = buffer
    streaks: dict = {}
    reported = [_run(errors, logger, streaks, T0 + timedelta(days=d), "a") for d in range(3)]
    assert [bool(r) for r in reported] == [False, False, True]


def test_occasional_hiccups_are_never_reported(buffer):
    errors, logger = buffer
    streaks: dict = {}
    for d in range(10):  # one timeout every other day, and a few in one burst
        now = T0 + timedelta(days=2 * d)
        assert _run(errors, logger, streaks, now, "a") == []
        assert _run(errors, logger, streaks, now + timedelta(minutes=30), "a") == []
    assert len(streaks) == 1


def test_errors_that_need_a_fix_are_reported_at_once(buffer):
    errors, logger = buffer
    logger.error("Config error: bad key")
    logger.error("Feed fetch failed for %s: %r", "x", TimeoutError())
    assert [e.line for e in triage(errors.errors, {}, T0)] == ["tests.ops: Config error: bad key"]


async def test_held_back_errors_send_nothing_and_their_streak_is_saved(mock_http, buffer, tmp_path):
    errors, logger = buffer
    logger.error("Feed fetch failed for %s: %r", "x", TimeoutError())

    async with aiohttp.ClientSession() as session:
        await report_errors(session, CONFIG, errors, "run", state_dir=tmp_path, now=T0)

    assert _posted(mock_http) == []
    (streak,) = json.loads((tmp_path / "ops.json").read_text())["transient"].values()
    assert streak == {"first": T0.isoformat(), "last": T0.isoformat(), "runs": 1, "reported": None}
