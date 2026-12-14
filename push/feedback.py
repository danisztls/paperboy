# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Feedback from the inbox: what curated messages ask for, and collecting the answers.

A curated task's inbox messages carry `feedback` (`FEEDBACK_OFFER`: like or dislike,
and a note). Each such message is logged when posted (`<state_dir>/feedback/sent.jsonl`:
its key with the task, item or topic behind it), since the key alone is a hash. At the
start of a run `collect_feedback` reads the inbox's `GET /feedback?after=<seq>` for every
inbox server the config posts to and appends each answer, joined with its sent entry, to
`<state_dir>/feedback/answers.jsonl`. The cursor is the highest `seq` already in that file
for the server. Nothing reads the answers yet: they are collected for later use.
"""

import hashlib
import json
import logging
import pathlib
from datetime import UTC, datetime, timedelta

import aiohttp

from util import utc_now_iso

log = logging.getLogger(__name__)

FEEDBACK_OFFER = {"choices": ["like", "dislike"], "note": True}
SENT_FILE = "sent.jsonl"
ANSWERS_FILE = "answers.jsonl"
# Sent entries older than this are dropped: an answer to an older message arrives unjoined.
SENT_KEEP_DAYS = 60
_PAGE = 500


def wants_feedback(task_cfg: dict) -> bool:
    """Whether a task's inbox messages ask for feedback: curated tasks only, for now."""
    return bool(task_cfg.get("curate"))


def record_sent(feedback_dir: pathlib.Path | None, entries: list[dict]) -> None:
    """Append what was posted with a feedback offer: one line per message, keyed by its `key`."""
    if feedback_dir is None or not entries:
        return
    try:
        feedback_dir.mkdir(parents=True, exist_ok=True)
        now = utc_now_iso()
        with (feedback_dir / SENT_FILE).open("a", encoding="utf-8") as f:
            for entry in entries:
                f.write(json.dumps({"at": now, **entry}, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("Could not log sent feedback offers: %s", exc)


def _read_jsonl(path: pathlib.Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _servers(config: dict) -> dict[str, tuple[str, str]]:
    """Every (url, token) the config posts to, by an id that doesn't hold the token."""
    from push.inbox import server  # push.inbox imports this module

    global_inbox = config.get("inbox") or {}
    blocks = [{}] + [
        p["inbox"]
        for task in config.get("tasks") or []
        for p in task.get("push") or []
        if isinstance(p.get("inbox"), dict)
    ]
    out: dict[str, tuple[str, str]] = {}
    for block in blocks:
        url, token = server(global_inbox, block)
        if url and token:
            sid = f"{url}#{hashlib.sha256(token.encode()).hexdigest()[:8]}"
            out[sid] = (url, token)
    return out


def _prune_sent(feedback_dir: pathlib.Path, sent: list[dict]) -> list[dict]:
    cutoff = (datetime.now(UTC) - timedelta(days=SENT_KEEP_DAYS)).isoformat()
    kept = [e for e in sent if str(e.get("at", "")) >= cutoff]
    if len(kept) < len(sent):
        lines = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in kept)
        (feedback_dir / SENT_FILE).write_text(lines, encoding="utf-8")
    return kept


async def _read_server(
    session: aiohttp.ClientSession, url: str, token: str, after: int
) -> list[dict]:
    records: list[dict] = []
    headers = {"Authorization": f"Bearer {token}"}
    while True:
        params = {"after": str(after), "limit": str(_PAGE)}
        async with session.get(f"{url}/feedback", params=params, headers=headers) as resp:
            if resp.status != 200:
                raise RuntimeError(f"inbox answered {resp.status}: {(await resp.text())[:200]}")
            data = await resp.json(content_type=None)
        page = data.get("feedback") or []
        records.extend(page)
        if not page or not data.get("more"):
            return records
        after = max(int(r["seq"]) for r in page)


async def collect_feedback(
    session: aiohttp.ClientSession, config: dict, feedback_dir: pathlib.Path
) -> int:
    """Append the inbox's new answers to `answers.jsonl`. Returns how many arrived.

    Failures are logged and skipped: feedback never holds a run back.
    """
    answers_path = feedback_dir / ANSWERS_FILE
    answers = _read_jsonl(answers_path)
    sent = _read_jsonl(feedback_dir / SENT_FILE)
    if sent:
        sent = _prune_sent(feedback_dir, sent)
    by_key = {e["key"]: e for e in sent if e.get("key")}

    total = 0
    for sid, (url, token) in _servers(config).items():
        after = max((int(a["seq"]) for a in answers if a.get("server") == sid), default=0)
        try:
            records = await _read_server(session, url, token, after)
        except (aiohttp.ClientError, TimeoutError, RuntimeError, KeyError, ValueError) as exc:
            log.warning("Could not read feedback from %s: %s", url, exc)
            continue
        if not records:
            continue
        feedback_dir.mkdir(parents=True, exist_ok=True)
        with answers_path.open("a", encoding="utf-8") as f:
            for record in records:
                entry = {"server": sid, **record, "sent": by_key.get(record.get("key"))}
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        total += len(records)
    if total:
        log.info("Collected %d feedback answer(s) into %s", total, answers_path)
    return total
