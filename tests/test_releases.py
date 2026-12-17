# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Releases task: GitHub API mocked with aioresponses, LLM faked, posts to a Discord webhook."""

import json
import re

import aiohttp
import pytest
from yarl import URL

from config import validate_config
from process.length import Addition, BudgetedText
from process.releases import Triage, UrgentRepo
from pull.release import changelog_lines
from tasks import process_releases_task
from tests.conftest import WEBHOOK_URL, FakeLLMAdapter, make_ctx

REPO = "acme/widget"
API = re.compile(r"^https://api\.github\.com/repos/acme/widget/releases.*$")
NAME = "releases"


def _rel(tag, body, *, pre=False, day=1):
    return {
        "tag_name": tag,
        "name": tag,
        "html_url": f"https://github.com/{REPO}/releases/tag/{tag}",
        "published_at": f"2026-12-{day:02d}T00:00:00Z",
        "prerelease": pre,
        "draft": False,
        "body": body,
    }


def _pr(n, text):
    return f"* {text} by @dev in https://github.com/{REPO}/pull/{n}"


BODY_1 = "## What's Changed\n" + "\n".join([_pr(1, "Add A"), _pr(2, "Fix B")])
BODY_2 = (
    "## What's Changed\n"
    + "\n".join([_pr(1, "Add A"), _pr(2, "Fix B"), _pr(3, "Patch CVE-2026-1 in parser")])
    + "\n\n## New Contributors\n* @x made their first contribution in "
    + f"https://github.com/{REPO}/pull/3\n\n**Full Changelog**: https://github.com/{REPO}/compare/v1...v2"
)


def _cfg(**releases):
    cfg = {
        "name": NAME,
        "pull": [{"release": {"repo": REPO, "name": "Widget"}}],
        "push": [{"discord": {"webhook": WEBHOOK_URL, "wrap": False}}],
    }
    if releases:
        cfg["releases"] = releases
    return cfg


def _posts(mock_http) -> list[str]:
    return [
        json.loads(c.kwargs["data"])["content"]
        for c in mock_http.requests.get(("POST", URL(WEBHOOK_URL)), [])
    ]


def _state(task_state):
    return {"tasks": {NAME: task_state}}


def test_changelog_lines_keys_by_pr_and_drops_credits():
    lines = changelog_lines(BODY_2)
    assert lines == [
        ("pr:1", "Add A in #1"),
        ("pr:2", "Fix B in #2"),
        ("pr:3", "Patch CVE-2026-1 in parser in #3"),
    ]
    assert changelog_lines("> [!WARNING]\n> Breaking: drop Python 3.9") == [
        ("t:breaking drop python 3 9", "Breaking: drop Python 3.9")
    ]


async def test_first_look_records_without_posting(mock_http):
    mock_http.get(API, payload=[_rel("v1", BODY_1)])
    async with aiohttp.ClientSession() as session:
        out = await process_releases_task(_cfg(), {}, make_ctx(session))
    rs = out[NAME]["repos"][REPO]
    assert rs["tags"] == ["v1"] and rs["keys"] == ["pr:1", "pr:2"] and rs["pending"] == []
    assert out[NAME]["last_digest"]  # the digest clock starts now
    assert _posts(mock_http) == []


async def test_new_lines_wait_for_digest(mock_http):
    prev = {
        "last_digest": "2099-01-01T00:00:00+00:00",
        "repos": {REPO: {"tags": ["v1"], "keys": ["pr:1", "pr:2"], "pending": []}},
    }
    mock_http.get(API, payload=[_rel("v2", BODY_2, day=2), _rel("v1", BODY_1)])
    llm = FakeLLMAdapter()
    llm.queue_structured(Triage(urgent=[]))
    async with aiohttp.ClientSession() as session:
        out = await process_releases_task(_cfg(), _state(prev), make_ctx(session, summarize=llm))
    pending = out[NAME]["repos"][REPO]["pending"]
    assert [p["tag"] for p in pending] == ["v2"]
    assert pending[0]["lines"] == ["Patch CVE-2026-1 in parser in #3"]  # only the unseen line
    assert "[0] Patch CVE-2026-1" in llm.structured_calls[0]["prompt"]
    assert _posts(mock_http) == []


async def test_urgent_line_posts_now_and_leaves_digest(mock_http):
    prev = {
        "last_digest": "2099-01-01T00:00:00+00:00",
        "repos": {REPO: {"tags": ["v1"], "keys": ["pr:1", "pr:2"], "pending": []}},
    }
    mock_http.get(API, payload=[_rel("v2", BODY_2, day=2)])
    mock_http.post(WEBHOOK_URL, status=204)
    llm = FakeLLMAdapter()
    llm.queue_structured(
        Triage(urgent=[UrgentRepo(repo=REPO, line_ids=[0, 99], summary="Upgrade to v2: CVE.")])
    )
    async with aiohttp.ClientSession() as session:
        out = await process_releases_task(_cfg(), _state(prev), make_ctx(session, summarize=llm))
    (post,) = _posts(mock_http)
    assert "## Widget v2\n" in post and "Upgrade to v2: CVE." in post
    assert out[NAME]["repos"][REPO]["pending"][0]["lines"] == []


async def test_urgent_triage_weighs_context_and_hides_line_ids(mock_http):
    """The repo's `context` reaches the triage under its heading, and line ids the model echoes
    into its summary ("(0)") are removed: they meant nothing to the reader. PR numbers stay."""
    prev = {
        "last_digest": "2099-01-01T00:00:00+00:00",
        "repos": {REPO: {"tags": ["v1"], "keys": ["pr:1", "pr:2"], "pending": []}},
    }
    mock_http.get(API, payload=[_rel("v2", BODY_2, day=2)])
    mock_http.post(WEBHOOK_URL, status=204)
    llm = FakeLLMAdapter()
    summary = "Update to v2. A parser hole is patched (0) in (#3), see (2026)."
    llm.queue_structured(Triage(urgent=[UrgentRepo(repo=REPO, line_ids=[0], summary=summary)]))
    cfg = _cfg()
    cfg["pull"][0]["release"]["context"] = "Parses untrusted files with it."
    async with aiohttp.ClientSession() as session:
        await process_releases_task(cfg, _state(prev), make_ctx(session, summarize=llm))
    prompt = llm.structured_calls[0]["prompt"]
    assert f"## {REPO}\nHow the reader uses it: Parses untrusted files with it.\n[0]" in prompt
    (post,) = _posts(mock_http)
    assert "A parser hole is patched in (#3), see (2026)." in post


async def test_failed_urgent_post_saves_nothing(mock_http):
    prev = {
        "last_digest": "2099-01-01T00:00:00+00:00",
        "repos": {REPO: {"tags": ["v1"], "keys": ["pr:1", "pr:2"], "pending": []}},
    }
    mock_http.get(API, payload=[_rel("v2", BODY_2, day=2)])
    mock_http.post(WEBHOOK_URL, status=500, repeat=True)
    llm = FakeLLMAdapter()
    llm.queue_structured(Triage(urgent=[UrgentRepo(repo=REPO, line_ids=[0], summary="CVE.")]))
    async with aiohttp.ClientSession() as session:
        out = await process_releases_task(_cfg(), _state(prev), make_ctx(session, summarize=llm))
    assert out == {}


async def test_digest_posts_pending_and_clears(mock_http):
    prev = {
        "last_digest": "2020-01-01T00:00:00+00:00",
        "repos": {
            REPO: {
                "tags": ["v1", "v2"],
                "keys": ["pr:1", "pr:2", "pr:3"],
                "pending": [
                    {
                        "tag": "v2",
                        "url": f"https://github.com/{REPO}/releases/tag/v2",
                        "published": None,
                        "prerelease": False,
                        "lines": ["Fix B in #2"],
                    }
                ],
            }
        },
    }
    mock_http.get(API, payload=[_rel("v2", BODY_2, day=2)])
    mock_http.post(WEBHOOK_URL, status=204)
    llm = FakeLLMAdapter()
    llm.queue_structured(BudgetedText(text="- Fixes B (#2)"))
    cfg = _cfg(digest="1w", urgent=False)
    cfg["pull"][0]["release"]["context"] = "Embedded in a desktop app."
    async with aiohttp.ClientSession() as session:
        out = await process_releases_task(cfg, _state(prev), make_ctx(session, summarize=llm))
    assert (
        "How the reader uses Widget: Embedded in a desktop app."
        in (llm.structured_calls[0]["instructions"])
    )
    (post,) = _posts(mock_http)
    assert "## Widget · v2\n- Fixes B (#2)" in post
    assert out[NAME]["repos"][REPO]["pending"] == []
    assert out[NAME]["last_digest"] > "2020"


async def test_digest_falls_back_to_raw_lines(mock_http):
    prev = {
        "last_digest": "2020-01-01T00:00:00+00:00",
        "repos": {
            REPO: {
                "tags": ["v1"],
                "keys": [],
                "pending": [
                    {"tag": "v1", "url": "", "published": None, "prerelease": False, "lines": ["X"]}
                ],
            }
        },
    }
    mock_http.get(API, payload=[_rel("v1", BODY_1)])
    mock_http.post(WEBHOOK_URL, status=204)
    llm = FakeLLMAdapter()
    llm.queue_structured(None)
    async with aiohttp.ClientSession() as session:
        await process_releases_task(
            _cfg(urgent=False), _state(prev), make_ctx(session, summarize=llm)
        )
    assert "## Widget · v1\n- X" in _posts(mock_http)[0]


async def test_prereleases_off_by_default(mock_http):
    prev = {
        "last_digest": "2099-01-01T00:00:00+00:00",
        "repos": {REPO: {"tags": ["v1"], "keys": [], "pending": []}},
    }
    mock_http.get(API, payload=[_rel("v2-beta", BODY_2, pre=True, day=2)])
    async with aiohttp.ClientSession() as session:
        out = await process_releases_task(_cfg(urgent=False), _state(prev), make_ctx(session))
    assert out[NAME]["repos"][REPO]["pending"] == []


async def test_github_down_saves_nothing(mock_http):
    mock_http.get(API, status=503)
    async with aiohttp.ClientSession() as session:
        assert await process_releases_task(_cfg(), {}, make_ctx(session)) == {}


@pytest.mark.parametrize(
    ("task", "error"),
    [
        (
            {"pull": [{"release": {"repo": "acme/widget"}}, {"feed": {"url": "https://x/f"}}]},
            "cannot mix release",
        ),
        (
            {"pull": [{"release": {"repo": "acme/widget"}}, {"release": {"repo": "acme/widget"}}]},
            "duplicate release repo",
        ),
        ({"pull": [{"release": {"repo": "not a repo"}}]}, "pattern"),
        ({"pull": [{"release": {"repo": "a/b", "match": "("}}]}, "invalid regex"),
    ],
)
def test_config_validation(task, error):
    cfg = {"tasks": [{"name": "r", "push": [{"discord": {"webhook": "https://d/w"}}], **task}]}
    errors = validate_config(cfg)
    assert any(error in e for e in errors), json.dumps(errors)


INBOX = "https://inbox.example"
OTHER = "acme/gadget"
OTHER_API = re.compile(r"^https://api\.github\.com/repos/acme/gadget/releases.*$")


def _pending(repo, tag, line):
    return {
        "tags": [tag],
        "keys": [],
        "pending": [
            {
                "tag": tag,
                "url": f"https://github.com/{repo}/releases/tag/{tag}",
                "published": None,
                "prerelease": False,
                "lines": [line],
            }
        ],
    }


async def test_digest_one_inbox_message_per_repo_with_tags(mock_http):
    cfg = {
        "name": NAME,
        "releases": {"urgent": False},
        "pull": [
            {"release": {"repo": REPO, "name": "Widget", "inbox": {"tags": {"topic": ["web"]}}}},
            {"release": {"repo": OTHER, "instructions": "Only breaking changes."}},
        ],
        "push": [{"inbox": {"channel": "releases", "url": INBOX, "token": "t"}}],
    }
    prev = {
        "last_digest": "2020-01-01T00:00:00+00:00",
        "repos": {REPO: _pending(REPO, "v2", "A"), OTHER: _pending(OTHER, "v9", "B")},
    }
    mock_http.get(API, payload=[_rel("v2", BODY_1)])
    mock_http.get(OTHER_API, payload=[])
    mock_http.post(f"{INBOX}/releases", payload={"id": "1"}, status=200)
    mock_http.post(f"{INBOX}/releases", status=400, payload={"error": "no"}, repeat=True)
    llm = FakeLLMAdapter()
    llm.queue_structured(BudgetedText(text="- A"))
    llm.queue_structured(BudgetedText(text="- B"))
    async with aiohttp.ClientSession() as session:
        out = await process_releases_task(cfg, _state(prev), make_ctx(session, summarize=llm))
    sent = [c.kwargs["json"] for c in mock_http.requests[("POST", URL(f"{INBOX}/releases"))]]
    first = sent[0]
    assert first["title"] == "Widget · v2"
    assert first["tags"] == {"task": ["releases"], "topic": ["web"], "project": ["widget"]}
    assert first["details"] == [{"label": "Changelog", "text": "v2\n- A"}]
    assert any("Only breaking changes." in c["instructions"] for c in llm.structured_calls)
    # Widget went out, gadget was refused: only gadget stays pending, the clock waits.
    repos = out[NAME]["repos"]
    assert repos[REPO]["pending"] == [] and repos[OTHER]["pending"][0]["tag"] == "v9"
    assert out[NAME]["last_digest"].startswith("2020")


async def test_an_urgent_inbox_message_keeps_the_lines_it_was_flagged_for(mock_http):
    cfg = {
        "name": NAME,
        "pull": [{"release": {"repo": REPO, "name": "Widget"}}],
        "push": [{"inbox": {"channel": "releases", "url": INBOX, "token": "t"}}],
    }
    prev = {
        "last_digest": "2099-01-01T00:00:00+00:00",
        "repos": {REPO: {"tags": ["v1"], "keys": [], "pending": []}},
    }
    mock_http.get(API, payload=[_rel("v2", BODY_2, day=2)])
    mock_http.post(f"{INBOX}/releases", payload={"id": "1"}, status=200)
    llm = FakeLLMAdapter()
    past = [Addition(sentence="Upgrade now.", adds="What to do.")]
    llm.queue_structured(
        Triage(urgent=[UrgentRepo(repo=REPO, line_ids=[2], summary="CVE.", additions=past)])
    )
    async with aiohttp.ClientSession() as session:
        await process_releases_task(cfg, _state(prev), make_ctx(session, summarize=llm))
    (sent,) = [c.kwargs["json"] for c in mock_http.requests[("POST", URL(f"{INBOX}/releases"))]]
    changelog, extra = sent["details"]
    assert changelog["label"] == "Changelog" and changelog["text"].startswith("v2\n- ")
    assert "CVE-2026-1" in changelog["text"] and changelog["text"].count("\n- ") == 1
    assert extra["label"] == "Length" and "- Upgrade now.\n  adds: What to do." in extra["text"]
