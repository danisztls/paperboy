# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for collecting the inbox's feedback answers."""

import json
import re
from datetime import UTC, datetime, timedelta

import aiohttp

from push.feedback import ANSWERS_FILE, CURSOR_FILE, SENT_FILE, collect_feedback, record_sent

INBOX = "https://inbox.example"
FEEDBACK = re.compile(rf"^{re.escape(INBOX)}/feedback\?.*$")
CONFIG = {"inbox": {"url": INBOX, "token": "inb_test"}, "tasks": []}


def _record(
    seq: int,
    key: str,
    choice: str | None = "like",
    note: str | None = None,
    message: str | None = None,
) -> dict:
    return {
        "seq": seq,
        "message": message or f"m{seq}",
        "channel": "news",
        "key": key,
        "title": "T",
        "source": "S",
        "choice": choice,
        "note": note,
        "at": "2026-12-14T12:00:00.000Z",
    }


def _answers(path) -> list[dict]:
    return [json.loads(line) for line in (path / ANSWERS_FILE).read_text().splitlines()]


async def test_answers_are_appended_joined_with_what_was_sent(mock_http, tmp_path):
    record_sent(tmp_path, [{"key": "pb-a", "task": "news", "kind": "item", "url": "https://x/a"}])
    mock_http.get(
        FEEDBACK, payload={"feedback": [_record(1, "pb-a"), _record(2, "pb-z")], "more": False}
    )
    async with aiohttp.ClientSession() as session:
        assert await collect_feedback(session, CONFIG, tmp_path) == 2

    first, second = _answers(tmp_path)
    assert first["server"].startswith(f"{INBOX}#") and "inb_test" not in first["server"]
    assert first["choice"] == "like" and first["sent"]["url"] == "https://x/a"
    assert second["sent"] is None  # nothing logged for that key


async def test_the_cursor_is_the_highest_seq_already_collected_and_pages_are_followed(
    mock_http, tmp_path
):
    mock_http.get(FEEDBACK, payload={"feedback": [_record(4, "pb-a")], "more": False})
    async with aiohttp.ClientSession() as session:
        await collect_feedback(session, CONFIG, tmp_path)
        mock_http.get(FEEDBACK, payload={"feedback": [_record(5, "pb-b")], "more": True})
        mock_http.get(FEEDBACK, payload={"feedback": [_record(6, "pb-a", None)], "more": False})
        assert await collect_feedback(session, CONFIG, tmp_path) == 2

    afters = [
        call.kwargs["params"]["after"]
        for (method, url), calls in mock_http.requests.items()
        for call in calls
        if method == "GET"
    ]
    assert afters == ["0", "4", "5"]
    assert [a["seq"] for a in _answers(tmp_path)] == [4, 5, 6]


async def test_a_failed_read_is_skipped(mock_http, tmp_path, caplog):
    mock_http.get(FEEDBACK, status=500, body="down")
    async with aiohttp.ClientSession() as session:
        assert await collect_feedback(session, CONFIG, tmp_path) == 0
    assert "Could not read feedback" in caplog.text
    assert not (tmp_path / ANSWERS_FILE).exists()


async def test_no_inbox_no_request(mock_http, tmp_path, monkeypatch):
    monkeypatch.delenv("INBOX_URL", raising=False)
    monkeypatch.delenv("INBOX_TOKEN", raising=False)
    async with aiohttp.ClientSession() as session:
        assert await collect_feedback(session, {"tasks": []}, tmp_path) == 0
    assert not mock_http.requests


async def test_old_sent_entries_are_dropped(mock_http, tmp_path):
    old = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    (tmp_path / SENT_FILE).write_text(
        json.dumps({"at": old, "key": "pb-old"})
        + "\n"
        + json.dumps({"at": "9999", "key": "pb-new"})
        + "\n"
    )
    mock_http.get(FEEDBACK, payload={"feedback": [], "more": False})
    async with aiohttp.ClientSession() as session:
        await collect_feedback(session, CONFIG, tmp_path)
    assert [
        json.loads(line)["key"] for line in (tmp_path / SENT_FILE).read_text().splitlines()
    ] == ["pb-new"]


async def test_answers_to_other_publishers_are_skipped_but_read_past(mock_http, tmp_path):
    mock_http.get(
        FEEDBACK,
        payload={"feedback": [_record(1, "pb-a"), _record(2, "other-test")], "more": False},
    )
    async with aiohttp.ClientSession() as session:
        assert await collect_feedback(session, CONFIG, tmp_path) == 1
    assert [a["key"] for a in _answers(tmp_path)] == ["pb-a"]
    assert list(json.loads((tmp_path / CURSOR_FILE).read_text()).values()) == [2]


async def test_a_later_answer_replaces_the_earlier_one_to_the_same_message(mock_http, tmp_path):
    mock_http.get(
        FEEDBACK,
        payload={
            "feedback": [
                _record(1, "pb-a", message="m1"),
                _record(2, "pb-b", message="m2"),
                _record(3, "pb-a", None, "a note", message="m1"),
            ],
            "more": False,
        },
    )
    async with aiohttp.ClientSession() as session:
        assert await collect_feedback(session, CONFIG, tmp_path) == 3
    answers = _answers(tmp_path)
    assert [(a["message"], a["note"]) for a in answers] == [("m2", None), ("m1", "a note")]


async def test_an_answer_deleted_once_acted_on_is_not_collected_again(mock_http, tmp_path):
    mock_http.get(FEEDBACK, payload={"feedback": [_record(7, "pb-a")], "more": False})
    async with aiohttp.ClientSession() as session:
        await collect_feedback(session, CONFIG, tmp_path)
        (tmp_path / ANSWERS_FILE).write_text("")  # acted on
        mock_http.get(FEEDBACK, payload={"feedback": [], "more": False})
        await collect_feedback(session, CONFIG, tmp_path)
    afters = [
        call.kwargs["params"]["after"]
        for (method, url), calls in mock_http.requests.items()
        for call in calls
        if method == "GET"
    ]
    assert afters == ["0", "7"]


async def test_without_a_cursor_file_the_answers_give_the_cursor(mock_http, tmp_path):
    mock_http.get(FEEDBACK, payload={"feedback": [_record(3, "pb-a")], "more": False})
    async with aiohttp.ClientSession() as session:
        await collect_feedback(session, CONFIG, tmp_path)
        (tmp_path / CURSOR_FILE).unlink()
        mock_http.get(FEEDBACK, payload={"feedback": [], "more": False})
        await collect_feedback(session, CONFIG, tmp_path)
    afters = [
        call.kwargs["params"]["after"]
        for (method, url), calls in mock_http.requests.items()
        for call in calls
        if method == "GET"
    ]
    assert afters == ["0", "3"]
