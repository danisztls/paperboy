# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Push step shared by every task kind: post to the task's targets in one place.

A task notifies through `discord` and/or `inbox`. The first of those listed in its
`push` block is the primary: its result decides what is retried (failed items are
left unseen; a failed digest or text post means no state is saved). The other
targets, `file` included, are best effort and only see what the primary delivered,
so a retried item never reaches them twice.
"""

import logging
from dataclasses import replace as dc_replace
from typing import Literal

from config import get_discord_cfg, get_file_path
from pipeline import Item, PushContext, Target
from push.discord import (
    DiscordDigestTarget,
    DiscordEmbedTarget,
    DiscordMarkdownTarget,
    DiscordTextTarget,
)
from push.file import FileDigestTarget, FileItemTarget
from push.inbox import InboxDigestTarget, InboxItemTarget
from tasks.context import RunContext
from transient import TRANSIENT

log = logging.getLogger(__name__)

Mode = Literal["items", "text", "digest"]
NOTIFY_TARGETS = ("discord", "inbox")
_LABELS = {"discord": "Discord", "inbox": "inbox", "file": "file"}


def notify_targets(task_cfg: dict) -> list[str]:
    """The task's notifying targets (`discord`, `inbox`) in the order its push block lists them."""
    names = [k for item in task_cfg.get("push", []) for k in NOTIFY_TARGETS if item.get(k)]
    return list(dict.fromkeys(names))


def _configured(task_cfg: dict) -> list[str]:
    names = notify_targets(task_cfg)
    if get_file_path(task_cfg):
        names.append("file")
    return names


def _target(name: str, mode: Mode, task_cfg: dict) -> Target:
    if name == "discord":
        if mode == "digest":
            return DiscordDigestTarget()
        if mode == "text":
            return DiscordTextTarget()
        if get_discord_cfg(task_cfg).get("format") == "markdown":
            return DiscordMarkdownTarget()
        return DiscordEmbedTarget()
    if name == "inbox":
        return InboxDigestTarget() if mode == "digest" else InboxItemTarget()
    return FileDigestTarget() if mode == "digest" else FileItemTarget()


async def deliver(
    ctx: RunContext, task_cfg: dict, push_ctx: PushContext, name: str, *, mode: Mode
) -> set[str] | None:
    """Post to the primary target, then the rest.

    Returns the items the primary failed to post (url, or id for a url-less
    item), or None when the task
    must not save state (a digest or text post the primary refused outright, or
    a task with no notifying target).
    """
    # Targets only see the task cfg; the global inbox block rides along for url/token defaults.
    # Messages asking for feedback are logged under the state dir (`push.feedback`).
    task_cfg = {
        **task_cfg,
        "_global_inbox": ctx.config.get("inbox") or {},
        "_feedback_dir": ctx.feedback_dir,
    }
    targets = _configured(task_cfg)
    if not targets or targets[0] == "file":
        log.error("[%s] No discord or inbox target to post to", name)
        return None
    primary, *rest = targets

    try:
        failed = await _target(primary, mode, task_cfg).push(push_ctx, task_cfg, ctx.session)
    except Exception:
        log.error("[%s] Failed to post to %s — state not saved", name, _LABELS[primary])
        return None
    if mode == "digest":
        log.info("[%s] Posted digest to %s", name, _LABELS[primary])
    else:
        posted = len(push_ctx.items) - len(failed)
        if posted > 0:
            log.info("[%s] Posted %d item(s) to %s", name, posted, _LABELS[primary])

    delivered = push_ctx
    if failed:
        delivered = dc_replace(
            push_ctx, items=[it for it in push_ctx.items if (it.url or it.id) not in failed]
        )
    for other in rest:
        try:
            await _target(other, mode, task_cfg).push(delivered, task_cfg, ctx.session)
        except Exception as exc:
            log.error("[%s] Posting to %s failed: %s", name, _LABELS[other], exc)
    return failed


async def deliver_text(
    ctx: RunContext, task_cfg: dict, items: list[Item], name: str, *, retry: bool = True
) -> bool:
    """Post plain-text reports (research, weather, finance). False means: don't save state.

    With `retry`, a report the primary failed to post holds back state, so the next run
    posts it again (weather and finance: a cheap re-pull, and the same item id gives the
    inbox the same key, so a report that did arrive is replaced rather than repeated).
    Without it only an outright refusal does.
    """
    failed = await deliver(ctx, task_cfg, PushContext(items=items), name, mode="text")
    if failed is None:
        return False
    if failed and retry:
        log.error(
            "[%s] Report not posted — state not saved, retrying next run", name, extra=TRANSIENT
        )
        return False
    return True
