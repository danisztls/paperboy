# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Releases task: GitHub releases gathered into a periodic digest, urgent changes sent at once.

Every run (the task's `period`) reads each repo's releases and keeps the changelog lines
not reported before as `pending`. New lines go through an LLM triage; urgent ones (security,
breaking changes, data loss, by default) are posted right away and leave `pending`. When the
`releases.digest` period has elapsed, everything pending is summarized and posted, one
message per repo. A repo seen for the first time is only recorded, so adding one never floods.
"""

import asyncio
import logging
from datetime import UTC, datetime

from config import get_release_cfgs, parse_period, task_title
from pipeline import Detail, Item
from process import length
from process.details import additions_lines
from process.releases import summarize_digest, triage
from pull.release import fetch_releases, selected
from push.inbox import tag_groups
from tasks.context import RunContext
from tasks.delivery import deliver_text
from tasks.due import is_due
from util import utc_now_iso

log = logging.getLogger(__name__)

DEFAULT_DIGEST = "1w"
TAGS_MAX = 200
KEYS_MAX = 5000
RAW_LINES_MAX = 20  # lines shown when a repo's summary fails
URGENT_PRIORITY = 4


def display_name(cfg: dict) -> str:
    return cfg.get("name") or cfg["repo"].split("/")[-1]


def _tags(cfg: dict) -> dict[str, list[str]]:
    """The repo's inbox tags, its name added to the group `project`."""
    groups = tag_groups((cfg.get("inbox") or {}).get("tags"))
    return {**groups, "project": [*groups.get("project", []), display_name(cfg)]}


def _versions(entries: list[dict]) -> str:
    tags = [e["tag"] for e in entries]
    if len(tags) <= 3:
        return ", ".join(tags)
    return f"{tags[0]} … {tags[-1]} ({len(tags)} releases)"


def _changelog(entries: list[dict], spots=None) -> Detail:
    """The changelog lines a message was written from, under their release's tag: every
    pending line, or only the (pending index, line index) `spots`."""
    blocks = []
    for idx, entry in enumerate(entries):
        lines = [
            line for li, line in enumerate(entry["lines"]) if spots is None or (idx, li) in spots
        ]
        if lines:
            blocks.append("\n".join([entry["tag"], *(f"- {line}" for line in lines)]))
    return Detail("Changelog", "\n\n".join(blocks))


def _record_new(rs: dict, releases) -> list[tuple[int, list[str]]]:
    """Append each unseen release to `rs["pending"]` with only its unseen lines.
    Returns `(pending index, lines)` of the entries added."""
    seen_tags = set(rs["tags"])
    seen_keys = set(rs["keys"])
    added: list[tuple[int, list[str]]] = []
    for r in releases:
        if r.tag in seen_tags:
            continue
        fresh = [(k, t) for k, t in r.lines if k not in seen_keys]
        seen_keys.update(k for k, _ in fresh)
        seen_tags.add(r.tag)
        rs["keys"].extend(k for k, _ in fresh)
        rs["tags"].append(r.tag)
        rs["pending"].append(
            {
                "tag": r.tag,
                "url": r.url,
                "published": r.published,
                "prerelease": r.prerelease,
                "lines": [t for _, t in fresh],
            }
        )
        added.append((len(rs["pending"]) - 1, [t for _, t in fresh]))
    rs["tags"] = rs["tags"][-TAGS_MAX:]
    rs["keys"] = rs["keys"][-KEYS_MAX:]
    return added


async def _urgent_items(
    name: str,
    title: str,
    ctx: RunContext,
    settings: dict,
    cfg_by_repo: dict,
    repos: dict,
    added: dict,
) -> list[Item]:
    """Triage this run's new lines; flagged lines leave `pending` and become one item per repo."""
    urgent = settings.get("urgent", True)
    handle = ctx.llm.summarize
    if urgent is False or handle is None:
        return []
    ids: dict[int, tuple[str, int, int]] = {}  # id → (repo, pending index, line index)
    groups: dict[str, list[tuple[int, str]]] = {}
    for repo, entries in added.items():
        for idx, lines in entries:
            for li, text in enumerate(lines):
                ids[len(ids)] = (repo, idx, li)
                groups.setdefault(repo, []).append((len(ids) - 1, text))
    if not groups:
        return []
    flagged = await triage(
        groups,
        handle,
        criteria=urgent if isinstance(urgent, str) else None,
        contexts={r: c["context"] for r, c in cfg_by_repo.items() if c.get("context")},
        analysis=ctx.analysis,
        collector=ctx.collector,
        task=name,
    )
    items: list[Item] = []
    drop: set[tuple[str, int, int]] = set()
    for u in flagged:
        cfg = cfg_by_repo[u.repo]
        spots = [ids[i] for i in u.line_ids]
        drop.update(spots)
        pending = repos[u.repo]["pending"]
        entry = pending[max(idx for _, idx, _ in spots)]
        details = [_changelog(pending, {(idx, li) for r, idx, li in spots if r == u.repo})]
        if extra := additions_lines(
            [a.model_dump() for a in u.additions], length.RELEASE_URGENT.floor
        ):
            details.append(Detail("Length", "\n".join(extra)))
        items.append(
            Item(
                id=f"{name}:{u.repo}:{entry['tag']}",
                title=f"{display_name(cfg)} {entry['tag']}",
                source=title,
                url=entry["url"] or None,
                body=u.summary,
                meta={
                    "heading": True,
                    "priority": URGENT_PRIORITY,
                    "level": {"name": "urgent", "tone": "warning", "icon": "package"},
                    "tags": _tags(cfg),
                    "details": details,
                },
            )
        )
    for repo, idx, li in sorted(drop, reverse=True):
        del repos[repo]["pending"][idx]["lines"][li]
    return items


async def _digest_items(
    name: str, title: str, ctx: RunContext, settings: dict, cfg_by_repo: dict, repos: dict
) -> list[Item]:
    """One message per repo with pending releases, titled by the repo and its versions."""
    waiting = [repo for repo in cfg_by_repo if repos.get(repo, {}).get("pending")]
    date = datetime.now(UTC).astimezone().strftime("%Y-%m-%d")

    async def item(repo: str) -> Item:
        cfg = cfg_by_repo[repo]
        entries = repos[repo]["pending"]
        lines = [line for e in entries for line in e["lines"]]
        text = None
        if lines:
            extra = " ".join(filter(None, (settings.get("instructions"), cfg.get("instructions"))))
            text = await summarize_digest(
                display_name(cfg),
                lines,
                ctx.llm.summarize,
                context=cfg.get("context"),
                instructions=extra or None,
                analysis=ctx.analysis,
                collector=ctx.collector,
                task=name,
            )
            if not text:
                text = "\n".join(f"- {line}" for line in lines[:RAW_LINES_MAX])
                if len(lines) > RAW_LINES_MAX:
                    text += f"\n- …and {len(lines) - RAW_LINES_MAX} more"
        inbox = cfg.get("inbox") or {}
        latest = entries[-1]
        return Item(
            id=f"{name}:{repo}:{date}",
            title=f"{display_name(cfg)} · {_versions(entries)}",
            source=title,
            url=latest["url"] or None,
            body=text or "No changes beyond those already reported.",
            meta={
                "heading": True,
                "repo": repo,
                "tags": _tags(cfg),
                "details": [_changelog(entries)] if lines else [],
                **{k: inbox[k] for k in ("priority", "level") if inbox.get(k)},
            },
        )

    return list(await asyncio.gather(*(item(repo) for repo in waiting)))


async def process_releases_task(task_cfg: dict, state: dict, ctx: RunContext) -> dict:
    """Read releases, post urgent changes now and the digest when due. Returns {name: state} or {}."""
    name = task_cfg["name"]
    with ctx.capture_task(name, "releases"):
        settings = task_cfg.get("releases") or {}
        prev = state.get("tasks", {}).get(name, {})
        cfgs = get_release_cfgs(task_cfg)
        cfg_by_repo = {c["repo"]: c for c in cfgs}

        fetched = await asyncio.gather(*(fetch_releases(c["repo"], ctx.session) for c in cfgs))
        if all(f is None for f in fetched):
            return {}

        prev_repos = prev.get("repos", {})
        repos: dict = {}
        added: dict[str, list[tuple[int, list[str]]]] = {}
        for cfg, releases in zip(cfgs, fetched, strict=True):
            repo = cfg["repo"]
            old = prev_repos.get(repo)
            if releases is None:
                if old is not None:
                    repos[repo] = old
                continue
            kept = selected(cfg, releases)
            if old is None:
                keys = list(dict.fromkeys(k for r in kept for k, _ in r.lines))
                repos[repo] = {
                    "tags": [r.tag for r in kept][-TAGS_MAX:],
                    "keys": keys[-KEYS_MAX:],
                    "pending": [],
                }
                log.info("[%s] %s: first look, %d releases recorded", name, repo, len(kept))
                continue
            rs = {
                "tags": list(old.get("tags", [])),
                "keys": list(old.get("keys", [])),
                "pending": [dict(e, lines=list(e["lines"])) for e in old.get("pending", [])],
            }
            repos[repo] = rs
            if new := _record_new(rs, kept):
                added[repo] = new
                log.info("[%s] %s: %d new releases", name, repo, len(new))

        urgent = await _urgent_items(
            name, task_title(task_cfg), ctx, settings, cfg_by_repo, repos, added
        )

        now = datetime.now(UTC)
        digest_period = parse_period(settings.get("digest", DEFAULT_DIGEST))
        digest_due = ctx.force or is_due({"last_run": prev.get("last_digest")}, digest_period, now)
        digest = (
            await _digest_items(name, task_title(task_cfg), ctx, settings, cfg_by_repo, repos)
            if digest_due
            else []
        )

        items = urgent + digest
        if ctx.analysis:
            ctx.record_push(len(items))
            return {}

        # Urgent alerts first: if they fail nothing is saved, so the next run sees the same
        # releases as new and tries again.
        if urgent and not await deliver_text(ctx, task_cfg, urgent, name):
            return {}
        out = {"last_run": utc_now_iso(), "repos": repos}
        out["last_digest"] = prev.get("last_digest")
        if digest_due:
            # Each repo's message on its own: one refused keeps only that repo pending.
            posted = [it for it in digest if await deliver_text(ctx, task_cfg, [it], name)]
            for it in posted:
                repos[it.meta["repo"]]["pending"] = []
            if len(posted) == len(digest):
                out["last_digest"] = utc_now_iso()
        ctx.record_push(len(items))
        return {name: out}
