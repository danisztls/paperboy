# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Feedback from the inbox: what messages ask for, and collecting the answers.

Every task's inbox messages carry `feedback` (`FEEDBACK_OFFER`: like or dislike, and a
note), so curation and summaries alike can be judged. Each message is logged when posted
(`<state_dir>/feedback/sent.jsonl`: its key with the task, item or topic behind it and the
text shown), since the key alone is a hash. At the start of a run `collect_feedback`
reads the inbox's `GET /feedback?after=<seq>` for every inbox server the config posts to
and adds each answer to one of paperboy's own messages, joined with its sent entry, to
`<state_dir>/feedback/answers.jsonl`, one answer per message (a later one replaces it).
The cursor per server lives in `cursor.json`, apart from the answers, so `answers.jsonl` is a
to-do list: an answer is deleted from it once acted on, and isn't collected again.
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
CURSOR_FILE = "cursor.json"
# Every message key paperboy posts starts with this; answers to other publishers' messages are skipped.
KEY_PREFIX = "pb-"
# Sent entries older than this are dropped: an answer to an older message arrives unjoined.
SENT_KEEP_DAYS = 60
_PAGE = 500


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


def _read_cursor(feedback_dir: pathlib.Path, answers: list[dict]) -> dict[str, int]:
    """The highest `seq` read per server; before `cursor.json` existed, the highest collected."""
    try:
        data = json.loads((feedback_dir / CURSOR_FILE).read_text(encoding="utf-8"))
        return {str(sid): int(seq) for sid, seq in data.items()}
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as exc:
        log.warning("Could not read the feedback cursor, starting from the answers: %s", exc)
    cursor: dict[str, int] = {}
    for answer in answers:
        if sid := answer.get("server"):
            cursor[sid] = max(cursor.get(sid, 0), int(answer.get("seq") or 0))
    return cursor


def _write(path: pathlib.Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


async def collect_feedback(
    session: aiohttp.ClientSession, config: dict, feedback_dir: pathlib.Path
) -> int:
    """Add the inbox's new answers to paperboy's messages to `answers.jsonl`. Returns how many.

    An answer replaces an earlier one to the same message. Failures are logged and skipped:
    feedback never holds a run back.
    """
    answers_path = feedback_dir / ANSWERS_FILE
    answers = _read_jsonl(answers_path)
    cursor = _read_cursor(feedback_dir, answers)
    sent = _read_jsonl(feedback_dir / SENT_FILE)
    if sent:
        sent = _prune_sent(feedback_dir, sent)
    by_key = {e["key"]: e for e in sent if e.get("key")}

    total = 0
    read_any = False
    for sid, (url, token) in _servers(config).items():
        try:
            records = await _read_server(session, url, token, cursor.get(sid, 0))
        except (aiohttp.ClientError, TimeoutError, RuntimeError, KeyError, ValueError) as exc:
            log.warning("Could not read feedback from %s: %s", url, exc)
            continue
        if not records:
            continue
        read_any = True
        cursor[sid] = max(cursor.get(sid, 0), *(int(r["seq"]) for r in records))
        for record in records:
            if not str(record.get("key") or "").startswith(KEY_PREFIX):
                continue
            answers = [
                a
                for a in answers
                if (a.get("server"), a.get("message")) != (sid, record.get("message"))
            ]
            answers.append({"server": sid, **record, "sent": by_key.get(record.get("key"))})
            total += 1
    if read_any:
        feedback_dir.mkdir(parents=True, exist_ok=True)
        _write(answers_path, "".join(json.dumps(a, ensure_ascii=False) + "\n" for a in answers))
        _write(feedback_dir / CURSOR_FILE, json.dumps(cursor, indent=2) + "\n")
    if total:
        log.info("Collected %d feedback answer(s) into %s", total, answers_path)
    return total
