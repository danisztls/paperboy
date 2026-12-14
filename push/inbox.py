# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Inbox targets: post to a notification inbox's publish API (`POST <url>/<channel>`).

Each item becomes one message with its link in `links`; a digest becomes one message.
The inbox's URL and token come from the task's `inbox` push block, or from the
INBOX_URL and INBOX_TOKEN environment variables.
"""

import asyncio
import logging
import os
from datetime import UTC, datetime

import aiohttp

from config import get_inbox_cfg
from pipeline import Citation, Item, MemoryParagraph, PushContext, Target

log = logging.getLogger(__name__)

# The inbox's limits (its docs/publishing.md): title in characters, body in bytes of UTF-8.
_TITLE_LIMIT = 250
_BODY_LIMIT = 32 * 1024
_SOURCE_LIMIT = 100
_URL_LIMIT = 2048
_FAR_FUTURE = datetime.max.replace(tzinfo=UTC)
# The inbox takes 60 messages a minute per token; one a second keeps a big batch under it.
PACE_SECONDS = 1.0


class InboxError(Exception):
    pass


def _endpoint(cfg: dict) -> tuple[str, str, str]:
    """(url, token, channel) for a task's inbox block, falling back to the environment."""
    inbox = get_inbox_cfg(cfg)
    url = inbox.get("url") or os.environ.get("INBOX_URL", "")
    token = inbox.get("token") or os.environ.get("INBOX_TOKEN", "")
    channel = inbox.get("channel", "")
    if not url or not token or not channel:
        raise InboxError(
            "inbox push needs a channel, and a url and token (in config or INBOX_URL/INBOX_TOKEN)"
        )
    return url.rstrip("/"), token, channel


def _cut_bytes(text: str, limit: int) -> str:
    encoded = text.encode()
    if len(encoded) <= limit:
        return text
    return encoded[: limit - 3].decode(errors="ignore") + "…"


def _cut(text: str | None, limit: int) -> str | None:
    if not text:
        return None
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _item_envelope(item: Item, priority: int | None) -> dict:
    envelope: dict = {
        "title": _cut(item.title, _TITLE_LIMIT) or "Untitled",
        "body": _cut_bytes(item.body.strip(), _BODY_LIMIT)
        if item.body and item.body.strip()
        else None,
        "source": _cut(item.source, _SOURCE_LIMIT),
        "links": [{"url": item.url}]
        if item.url and item.url.startswith(("http://", "https://")) and len(item.url) <= _URL_LIMIT
        else None,
        "time": item.published.astimezone(UTC).isoformat().replace("+00:00", "Z")
        if item.published
        else None,
        "priority": priority,
    }
    return {k: v for k, v in envelope.items() if v is not None}


def _render_paragraph(para: MemoryParagraph, cite_map: dict[int, Citation] | None) -> str:
    text = para.text.rstrip()
    if para.citations and cite_map:
        links = [
            f"[{cit.source}]({cit.url})" if cit.url else f"[{cit.source}]"
            for id_ in para.citations
            if (cit := cite_map.get(id_))
        ]
        if links:
            text += " " + " ".join(links)
    if para.section:
        return f"### {para.section}\n\n{text}"
    return text


def _digest_envelope(
    name: str,
    memory: list[MemoryParagraph],
    cite_map: dict[int, Citation] | None,
    priority: int | None,
) -> dict | None:
    paragraphs = [_render_paragraph(p, cite_map) for p in memory if p.text.strip()]
    if not paragraphs:
        return None
    date_str = datetime.now(UTC).astimezone().strftime("%Y-%m-%d")
    envelope = {
        "title": _cut(f"{name} · {date_str}", _TITLE_LIMIT),
        "body": _cut_bytes("\n\n".join(paragraphs), _BODY_LIMIT),
        "source": _cut(name, _SOURCE_LIMIT),
        "priority": priority,
    }
    return {k: v for k, v in envelope.items() if v is not None}


async def post_to_inbox(session: aiohttp.ClientSession, cfg: dict, envelope: dict) -> str:
    """POST one envelope, retrying once on 429. Returns the message id."""
    url, token, channel = _endpoint(cfg)
    headers = {"Authorization": f"Bearer {token}"}
    for attempt in range(2):
        async with session.post(f"{url}/{channel}", json=envelope, headers=headers) as resp:
            if resp.status == 429 and attempt == 0:
                retry_after = min(float(resp.headers.get("Retry-After", "5")), 60.0)
                log.warning("Inbox rate limited, retrying after %.1f s", retry_after)
                await asyncio.sleep(retry_after)
                continue
            if resp.status != 200:
                try:
                    data = await resp.json(content_type=None)
                    reason = "; ".join([data.get("error", ""), *data.get("problems", [])])
                except Exception:
                    reason = (await resp.text())[:200]
                raise InboxError(f"inbox answered {resp.status}: {reason}")
            return (await resp.json(content_type=None)).get("id", "")
    raise InboxError("inbox still rate limited after a retry")


class InboxItemTarget(Target):
    """Posts each item as one inbox message, oldest first. Failures are logged and returned."""

    async def push(self, ctx: PushContext, cfg: dict, session) -> set[str]:
        priority = get_inbox_cfg(cfg).get("priority")
        failed: set[str] = set()
        for i, item in enumerate(sorted(ctx.items, key=lambda e: e.published or _FAR_FUTURE)):
            if i:
                await asyncio.sleep(PACE_SECONDS)
            try:
                await post_to_inbox(session, cfg, _item_envelope(item, priority))
                log.debug("[%s] Posted to inbox: %s", item.source, item.title[:80])
            except (InboxError, aiohttp.ClientError, TimeoutError) as exc:
                log.error("Inbox post failed for %s: %s", item.id, exc)
                if item.url:
                    failed.add(item.url)
        return failed


class InboxDigestTarget(Target):
    """Posts the memory digest as one inbox message. Raises when the inbox refuses it."""

    async def push(self, ctx: PushContext, cfg: dict, session) -> set[str]:
        if not ctx.memory:
            return set()
        envelope = _digest_envelope(
            cfg.get("name") or "digest",
            ctx.memory,
            ctx.cite_map,
            get_inbox_cfg(cfg).get("priority"),
        )
        if envelope is None:
            return set()
        try:
            await post_to_inbox(session, cfg, envelope)
        except (InboxError, aiohttp.ClientError, TimeoutError) as exc:
            log.error("[%s] Inbox digest post failed: %s", cfg.get("name") or "?", exc)
            raise
        return set()
