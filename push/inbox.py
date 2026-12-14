# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Inbox targets: post to a notification inbox's publish API (`POST <url>/<channel>`).

Each item becomes one message with its link in `links`; a digest becomes one message
with its most cited sources as `links`. An item's `meta` may carry `priority` and
`level` (overriding the task's), `skip_image` (no `images`), `fields` (shown as the message's `meta`) and `tags`
(after the task's configured tags and its name).
The inbox's URL and token come from the task's `inbox` push block, then the global
`inbox` block, then the INBOX_URL and INBOX_TOKEN environment variables.
"""

import asyncio
import hashlib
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
_META_TEXT_LIMIT = 500
_META_KEYS = 20
_META_KEY_LIMIT = 64
_LINKS = 3
_LINK_LABEL_LIMIT = 100
_TAGS = 10
_IMAGES = 4
_ALT_LIMIT = 500
_TAG_LIMIT = 32
_FAR_FUTURE = datetime.max.replace(tzinfo=UTC)
# The inbox takes 60 messages a minute per token; one a second keeps a big batch under it.
PACE_SECONDS = 1.0


class InboxError(Exception):
    pass


def server(global_inbox: dict | None, inbox: dict | None = None) -> tuple[str, str]:
    """(url, token): the task's inbox block, then the global one, then the environment."""
    inbox, global_inbox = inbox or {}, global_inbox or {}
    url = inbox.get("url") or global_inbox.get("url") or os.environ.get("INBOX_URL", "")
    token = inbox.get("token") or global_inbox.get("token") or os.environ.get("INBOX_TOKEN", "")
    return url.rstrip("/"), token


def _endpoint(cfg: dict) -> tuple[str, str, str]:
    """(url, token, channel) for a task's inbox block."""
    inbox = get_inbox_cfg(cfg)
    url, token = server(cfg.get("_global_inbox"), inbox)
    channel = inbox.get("channel", "")
    if not url or not token or not channel:
        raise InboxError(
            "inbox push needs a channel, and a url and token "
            "(in the task, the global inbox block, or INBOX_URL/INBOX_TOKEN)"
        )
    return url, token, channel


def message_key(task: str, ident: str) -> str:
    """A stable key per task and item: a re-post of the same item replaces the earlier message."""
    return "pb-" + hashlib.sha256(f"{task}\n{ident}".encode()).hexdigest()[:40]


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


def _item_meta(item: Item) -> dict | None:
    """The inbox's `meta`: a source's `Item.meta["fields"]`, then the curate reason as `why`."""
    meta: dict = {}
    for key, value in (item.meta.get("fields") or {}).items():
        if value is None or isinstance(value, (dict, list, tuple)) or len(meta) >= _META_KEYS:
            continue
        if isinstance(value, str):
            value = _cut(value, _META_TEXT_LIMIT)
            if not value:
                continue
        meta[str(key)[:_META_KEY_LIMIT]] = value
    if item.filter_reason and item.filter_pass is not False:
        if len(meta) >= _META_KEYS:
            meta.pop(next(reversed(meta)))
        meta["why"] = item.filter_reason.strip()[:_META_TEXT_LIMIT]
    return meta or None


def _item_links(item: Item) -> list[dict] | None:
    """The item's url, then its `meta["links"]` (`{url, label?}`), 3 at most."""
    links = ([{"url": item.url}] if item.url else []) + list(item.meta.get("links") or [])
    out: list[dict] = []
    for link in links:
        url = link.get("url") or ""
        if not url.startswith(("http://", "https://")) or len(url) > _URL_LIMIT:
            continue
        if any(o["url"] == url for o in out):
            continue
        label = _cut(link.get("label"), _LINK_LABEL_LIMIT)
        out.append({"url": url, "label": label} if label else {"url": url})
    return out[:_LINKS] or None


def _item_images(item: Item) -> list[dict] | None:
    """Up to 4 images by address (the inbox fetches and keeps its own copy), alt = the title.

    None when the feed ignores images (`meta["skip_image"]`, from `ignore.image`).
    """
    if item.meta.get("skip_image"):
        return None
    urls = item.images or ([item.image] if item.image else [])
    urls = [
        u
        for u in dict.fromkeys(urls)
        if u.startswith(("http://", "https://")) and len(u) <= _URL_LIMIT
    ]
    alt = _cut(item.title, _ALT_LIMIT)
    images = [{"url": u, "alt": alt} if alt else {"url": u} for u in urls[:_IMAGES]]
    return images or None


def _tags(task: str, inbox: dict, extra=()) -> list[str] | None:
    """The configured tags, then the task's name, then the item's own: one word each, 10 at most."""
    words = (
        "-".join(str(v).split())[:_TAG_LIMIT] for v in (*(inbox.get("tags") or []), task, *extra)
    )
    return list(dict.fromkeys(w for w in words if w))[:_TAGS] or None


def _item_envelope(item: Item, task: str, inbox: dict) -> dict:
    envelope: dict = {
        "title": _cut(item.title, _TITLE_LIMIT) or "Untitled",
        "body": _cut_bytes(item.body.strip(), _BODY_LIMIT)
        if item.body and item.body.strip()
        else None,
        "source": _cut(item.source, _SOURCE_LIMIT),
        "links": _item_links(item),
        "images": _item_images(item),
        "time": item.published.astimezone(UTC).isoformat().replace("+00:00", "Z")
        if item.published
        else None,
        "priority": item.meta.get("priority") or inbox.get("priority"),
        "level": item.meta.get("level") or inbox.get("level"),
        "key": message_key(task, item.id),
        "tags": _tags(task, inbox, item.meta.get("tags") or ()),
        "meta": _item_meta(item),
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


def _digest_links(
    memory: list[MemoryParagraph], cite_map: dict[int, Citation] | None
) -> list[dict] | None:
    """The digest's most cited sources (up to 3), most cited first, as the message's links."""
    counts: dict[str, int] = {}
    labels: dict[str, str] = {}
    for para in memory:
        for id_ in dict.fromkeys(para.citations):
            cit = (cite_map or {}).get(id_)
            if not cit or not cit.url or not cit.url.startswith(("http://", "https://")):
                continue
            if len(cit.url) > _URL_LIMIT:
                continue
            counts[cit.url] = counts.get(cit.url, 0) + 1
            labels.setdefault(cit.url, cit.source)
    top = sorted(counts, key=lambda u: -counts[u])[:_LINKS]
    links = [{"url": u, "label": _cut(labels[u], _LINK_LABEL_LIMIT)} for u in top]
    return [{k: v for k, v in link.items() if v} for link in links] or None


def _digest_envelope(
    name: str,
    memory: list[MemoryParagraph],
    cite_map: dict[int, Citation] | None,
    inbox: dict,
) -> dict | None:
    paragraphs = [_render_paragraph(p, cite_map) for p in memory if p.text.strip()]
    if not paragraphs:
        return None
    date_str = datetime.now(UTC).astimezone().strftime("%Y-%m-%d")
    envelope = {
        "title": _cut(f"{name} · {date_str}", _TITLE_LIMIT),
        "body": _cut_bytes("\n\n".join(paragraphs), _BODY_LIMIT),
        "source": _cut(name, _SOURCE_LIMIT),
        "links": _digest_links(memory, cite_map),
        "tags": _tags(name, inbox),
        "priority": inbox.get("priority"),
        "level": inbox.get("level"),
    }
    return {k: v for k, v in envelope.items() if v is not None}


async def post_to_inbox(session: aiohttp.ClientSession, cfg: dict, envelope: dict) -> str:
    """POST one envelope to a task's inbox channel. Returns the message id."""
    return await post_envelope(session, *_endpoint(cfg), envelope)


class _ImagesRefused(InboxError):
    pass


async def post_envelope(
    session: aiohttp.ClientSession, url: str, token: str, channel: str, envelope: dict
) -> str:
    """POST one envelope to <url>/<channel>. Returns the message id.

    Images never hold a message back: past the inbox's image allowance the message
    is sent again without them.
    """
    try:
        return await _post(session, url, token, channel, envelope)
    except _ImagesRefused as exc:
        log.warning("Inbox refused images (%s); posting without them", exc)
        bare = {k: v for k, v in envelope.items() if k != "images"}
        return await _post(session, url, token, channel, bare)


async def _post(
    session: aiohttp.ClientSession, url: str, token: str, channel: str, envelope: dict
) -> str:
    """One POST, retrying once on the per-minute rate limit."""
    headers = {"Authorization": f"Bearer {token}"}
    for attempt in range(2):
        async with session.post(f"{url}/{channel}", json=envelope, headers=headers) as resp:
            images_full = resp.status == 507 or (
                resp.status == 429 and "Retry-After" not in resp.headers
            )
            if images_full and envelope.get("images"):
                raise _ImagesRefused(await _reason(resp))
            if resp.status == 429 and attempt == 0:
                retry_after = min(float(resp.headers.get("Retry-After", "5")), 60.0)
                log.warning("Inbox rate limited, retrying after %.1f s", retry_after)
                await asyncio.sleep(retry_after)
                continue
            if resp.status != 200:
                raise InboxError(f"inbox answered {resp.status}: {await _reason(resp)}")
            data = await resp.json(content_type=None)
            for warning in data.get("warnings") or []:
                log.warning("Inbox: %s", warning)
            return data.get("id", "")
    raise InboxError("inbox still rate limited after a retry")


async def _reason(resp: aiohttp.ClientResponse) -> str:
    try:
        data = await resp.json(content_type=None)
        return "; ".join([data.get("error", ""), *data.get("problems", [])])
    except Exception:
        return (await resp.text())[:200]


class InboxItemTarget(Target):
    """Posts each item as one inbox message, oldest first. Failures are logged and returned."""

    async def push(self, ctx: PushContext, cfg: dict, session) -> set[str]:
        inbox = get_inbox_cfg(cfg)
        task = cfg.get("name") or ""
        failed: set[str] = set()
        for i, item in enumerate(sorted(ctx.items, key=lambda e: e.published or _FAR_FUTURE)):
            if i:
                await asyncio.sleep(PACE_SECONDS)
            try:
                await post_to_inbox(session, cfg, _item_envelope(item, task, inbox))
                log.debug("[%s] Posted to inbox: %s", item.source, item.title[:80])
            except (InboxError, aiohttp.ClientError, TimeoutError) as exc:
                log.error("Inbox post failed for %s: %s", item.id, exc)
                failed.add(item.url or item.id)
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
            get_inbox_cfg(cfg),
        )
        if envelope is None:
            return set()
        try:
            await post_to_inbox(session, cfg, envelope)
        except (InboxError, aiohttp.ClientError, TimeoutError) as exc:
            log.error("[%s] Inbox digest post failed: %s", cfg.get("name") or "?", exc)
            raise
        return set()
