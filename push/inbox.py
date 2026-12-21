# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Inbox targets: post to a notification inbox's publish API (`POST <url>/<channel>`).

Each item becomes one message with its link in `links`; a digest becomes one message per
topic, titled by the topic's label, its sources cited inline (no `links`: they would repeat
the body). Every task's messages ask for feedback (`push.feedback`). An item's `meta` may carry `priority` and
`level` (overriding the task's), `skip_image` (no `images`), `fields` (shown as the message's `meta`), `tags`
(a list, or a mapping of inbox tag group to list; after the task's configured tags and its name, which is
in the group `task`) and `details` (`pipeline.Detail`s, folded at the bottom after the curate reason as "Why").
The inbox's URL and token come from the task's `inbox` push block, then the global
`inbox` block, then the INBOX_URL and INBOX_TOKEN environment variables. An http:// URL is
upgraded to https://, with a warning, so the token never crosses the network in the clear.
"""

import asyncio
import hashlib
import logging
import os
from datetime import UTC, datetime

import aiohttp

from config import get_inbox_cfg, task_title
from pipeline import Citation, Detail, Item, MemoryParagraph, PushContext, Target
from push.feedback import FEEDBACK_OFFER, KEY_PREFIX, record_sent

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
_DETAILS = 4
_DETAIL_LABEL_LIMIT = 100
_DETAILS_TEXT_LIMIT = 32 * 1024  # every section's text together, in bytes of UTF-8
_FAR_FUTURE = datetime.max.replace(tzinfo=UTC)
# The inbox takes 60 messages a minute per token; one a second keeps a big batch under it.
PACE_SECONDS = 1.0


class InboxError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # the inbox's HTTP answer, for telling a hiccup from a refusal


def server(global_inbox: dict | None, inbox: dict | None = None) -> tuple[str, str]:
    """(url, token): the task's inbox block, then the global one, then the environment."""
    inbox, global_inbox = inbox or {}, global_inbox or {}
    url = inbox.get("url") or global_inbox.get("url") or os.environ.get("INBOX_URL", "")
    token = inbox.get("token") or global_inbox.get("token") or os.environ.get("INBOX_TOKEN", "")
    return _https(url.rstrip("/")), token


_warned_http: set[str] = set()


def _https(url: str) -> str:
    """`url` with http:// upgraded to https://: over http the token would cross the network in the
    clear before the inbox could redirect. Warns once per address."""
    if url[:7].lower() != "http://":
        return url
    upgraded = "https://" + url[7:]
    if url not in _warned_http:
        _warned_http.add(url)
        log.warning("Inbox url %s is http://; using %s instead", url, upgraded)
    return upgraded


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
    return KEY_PREFIX + hashlib.sha256(f"{task}\n{ident}".encode()).hexdigest()[:40]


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
    """The inbox's `meta`: a source's `Item.meta["fields"]`, 20 keys at most."""
    meta: dict = {}
    for key, value in (item.meta.get("fields") or {}).items():
        if value is None or isinstance(value, (dict, list, tuple)) or len(meta) >= _META_KEYS:
            continue
        if isinstance(value, str):
            value = _cut(value, _META_TEXT_LIMIT)
            if not value:
                continue
        meta[str(key)[:_META_KEY_LIMIT]] = value
    return meta or None


def fit_details(details) -> list[dict] | None:
    """`Detail`s as the inbox's `details`: 4 at most, labels on one line, empty ones dropped,
    each text cut to what the ones before it left of the 32 KB they share."""
    out: list[dict] = []
    left = _DETAILS_TEXT_LIMIT
    for label, text in details or ():
        label = _cut(" ".join(str(label).split()), _DETAIL_LABEL_LIMIT)
        text = str(text or "").rstrip()
        if not label or not text.strip() or left < 64 or len(out) >= _DETAILS:
            continue
        text = _cut_bytes(text, left)
        left -= len(text.encode())
        out.append({"label": label, "text": text})
    return out or None


def _item_details(item: Item) -> list[dict] | None:
    """The curate reason as "Why", then the item's own `meta["details"]`."""
    why = (
        [Detail("Why", item.filter_reason)]
        if item.filter_reason and item.filter_pass is not False
        else []
    )
    return fit_details([*why, *(item.meta.get("details") or ())])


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


# The inbox group holding the task's name, so a channel shared by tasks filters by task.
TASK_GROUP = "task"
# Groups whose tags are codes kept as written; every other tag is lowercased.
CASED_GROUPS = frozenset({"ticker"})


def tag_groups(tags) -> dict[str, list[str]]:
    """Tags as the inbox groups them: a mapping of group to words as is, a list as the group `""` (none)."""
    if not tags:
        return {}
    if isinstance(tags, dict):
        return {str(group): list(words or []) for group, words in tags.items()}
    return {"": list(tags)}


def _tags(inbox: dict, task: str = "", item_tags=None) -> dict[str, list[str]] | None:
    """The configured tags, then the task's name (group `task`), then the item's own tags.

    Each tag is made one word, lowercase unless its group is in `CASED_GROUPS`, cut to 32 characters and kept once per group; 10 at most in all.
    """
    out: dict[str, list[str]] = {}
    count = 0
    for groups in (
        tag_groups(inbox.get("tags")),
        {TASK_GROUP: [task]} if task else {},
        tag_groups(item_tags),
    ):
        for group, words in groups.items():
            for value in words:
                text = str(value) if group in CASED_GROUPS else str(value).lower()
                word = "-".join(text.split())[:_TAG_LIMIT]
                if not word or word in out.get(group, ()) or count >= _TAGS:
                    continue
                out.setdefault(group, []).append(word)
                count += 1
    return out or None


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
        "tags": _tags(inbox, task, item.meta.get("tags")),
        "meta": _item_meta(item),
        "feedback": FEEDBACK_OFFER,
        "details": _item_details(item),
    }
    return {k: v for k, v in envelope.items() if v is not None}


def _citation_links(para: MemoryParagraph, cite_map: dict[int, Citation] | None) -> list[str]:
    """The paragraph's citations as links, one per URL; a source cited more than once is numbered."""
    cites = list(
        {
            (cit.url or f"#{id_}"): cit
            for id_ in para.citations
            if (cit := (cite_map or {}).get(id_))
        }.values()
    )
    totals: dict[str, int] = {}
    for cit in cites:
        totals[cit.source] = totals.get(cit.source, 0) + 1
    seen: dict[str, int] = {}
    links = []
    for cit in cites:
        seen[cit.source] = seen.get(cit.source, 0) + 1
        label = f"{cit.source} {seen[cit.source]}" if totals[cit.source] > 1 else cit.source
        links.append(f"[{label}]({cit.url})" if cit.url else f"[{label}]")
    return links


def _render_paragraph(para: MemoryParagraph, cite_map: dict[int, Citation] | None) -> str:
    text = para.text.rstrip()
    if links := _citation_links(para, cite_map):
        text += " " + " ".join(links)
    return text


def _topic_ident(date_str: str, para: MemoryParagraph, index: int) -> str:
    """A topic message's id within its task: a rerun the same day replaces it."""
    return f"{date_str}:{para.topic or index}"


def _topic_envelopes(
    name: str,
    title: str,
    memory: list[MemoryParagraph],
    cite_map: dict[int, Citation] | None,
    inbox: dict,
) -> list[tuple[str, MemoryParagraph, dict]]:
    """One (id, paragraph, envelope) per topic: titled by its label, its section as a tag.

    A section is set only on the first topic of a group, so the ones after inherit it.
    """
    date_str = datetime.now(UTC).astimezone().strftime("%Y-%m-%d")
    out: list[tuple[str, MemoryParagraph, dict]] = []
    section = None
    for index, para in enumerate(memory):
        section = para.section or section
        if not para.text.strip():
            continue
        ident = _topic_ident(date_str, para, index)
        envelope = {
            "title": _cut(para.label, _TITLE_LIMIT) or date_str,
            "body": _cut_bytes(_render_paragraph(para, cite_map), _BODY_LIMIT),
            "source": _cut(title, _SOURCE_LIMIT),
            "tags": _tags(inbox, item_tags={"section": [section]} if section else None),
            "priority": inbox.get("priority"),
            "level": inbox.get("level"),
            "key": message_key(name, ident),
            "feedback": FEEDBACK_OFFER,
            "details": fit_details(para.details),
        }
        out.append((ident, para, {k: v for k, v in envelope.items() if v is not None}))
    return out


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
                raise InboxError(
                    f"inbox answered {resp.status}: {await _reason(resp)}", resp.status
                )
            data = await resp.json(content_type=None)
            for warning in data.get("warnings") or []:
                log.warning("Inbox: %s", warning)
            return data.get("id", "")
    raise InboxError("inbox still rate limited after a retry", 429)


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
        sent: list[dict] = []
        for i, item in enumerate(sorted(ctx.items, key=lambda e: e.published or _FAR_FUTURE)):
            if i:
                await asyncio.sleep(PACE_SECONDS)
            envelope = _item_envelope(item, task, inbox)
            try:
                await post_to_inbox(session, cfg, envelope)
                log.debug("[%s] Posted to inbox: %s", item.source, item.title[:80])
            except (InboxError, aiohttp.ClientError, TimeoutError) as exc:
                log.error("Inbox post failed for %s: %r", item.id, exc)
                failed.add(item.url or item.id)
                continue
            sent.append(
                {
                    "key": envelope["key"],
                    "task": task,
                    "kind": "item",
                    "id": item.id,
                    "url": item.url,
                    "title": item.title,
                    "source": item.source,
                    "reason": item.filter_reason,
                    "body": envelope.get("body"),
                    "summarized": bool(item.summary),
                    "details": envelope.get("details"),
                }
            )
        record_sent(cfg.get("_feedback_dir"), sent)
        return failed


class InboxDigestTarget(Target):
    """Posts the memory digest as one inbox message per topic.

    Raises when the inbox refuses any of them, after trying the rest: the run saves no
    state, and the rerun's topics replace today's by key rather than repeating them.
    """

    async def push(self, ctx: PushContext, cfg: dict, session) -> set[str]:
        if not ctx.memory:
            return set()
        name = cfg.get("name") or "digest"
        envelopes = _topic_envelopes(
            name, task_title(cfg), ctx.memory, ctx.cite_map, get_inbox_cfg(cfg)
        )
        refused: Exception | None = None
        sent: list[dict] = []
        for i, (ident, para, envelope) in enumerate(envelopes):
            if i:
                await asyncio.sleep(PACE_SECONDS)
            try:
                await post_to_inbox(session, cfg, envelope)
            except (InboxError, aiohttp.ClientError, TimeoutError) as exc:
                log.error("[%s] Inbox digest post failed for %s: %r", name, ident, exc)
                refused = exc
                continue
            cites = [c for n in para.citations if (c := (ctx.cite_map or {}).get(n))]
            sent.append(
                {
                    "key": envelope["key"],
                    "task": name,
                    "kind": "topic",
                    "id": ident,
                    "topic": para.topic,
                    "title": envelope.get("title"),
                    "text": para.text,
                    "urls": list(dict.fromkeys(c.url for c in cites if c.url)),
                    "details": envelope.get("details"),
                }
            )
        record_sent(cfg.get("_feedback_dir"), sent)
        if refused is not None:
            raise refused
        return set()
