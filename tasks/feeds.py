# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""RSS/digest task pipeline: pull feeds → summarize → curate → push → merge state."""

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import replace as dc_replace
from datetime import UTC, datetime

from config import (
    get_discord_cfg,
    get_feeds,
    is_youtube_feed_url,
    parse_color,
    parse_period,
    task_kind,
)
from config.scope import layer_dict, resolve_scoped
from pipeline import (
    Citation,
    CoverageUpdate,
    CurateResult,
    Detail,
    Item,
    MemoryParagraph,
    PushContext,
)
from process.curate import curate_items
from process.length import lead
from process.recall import select_ledger, select_related
from process.summarize import summarize_items
from pull.feed import RSSSource
from tasks.context import RunContext
from tasks.delivery import deliver
from tasks.due import DEFAULT_PERIOD, due_feeds
from tasks.feed_state import build_feed_task_state, topic_id
from util import utc_now_iso

log = logging.getLogger(__name__)


async def pull_feeds(
    source: RSSSource,
    feed_cfgs: list[dict],
    feeds_state: dict,
    ctx: RunContext,
    task_cfg: dict,
) -> tuple[dict[str, object], dict[str, dict]]:
    """Fetch all feeds concurrently. Returns ({url: PullResult | None}, {url: filter_log})."""

    async def _fetch_one(fc: dict):
        url = fc["url"]
        seen = (
            set()
            if ctx.analysis
            else {item["url"] for item in feeds_state.get(url, {}).get("items", [])}
        )
        is_yt = is_youtube_feed_url(url)
        overrides: dict = {}
        for key, yt_scoped in (
            ("ignore", True),
            ("skip", True),
            ("description", False),
            ("title", False),
        ):
            merged = resolve_scoped(key, ctx.config, task_cfg, fc, youtube=is_yt and yt_scoped)
            if merged:
                overrides[key] = merged
        effective_fc = {**fc, **overrides} if overrides else fc
        filter_log = (
            {
                "url_excluded": [],
                "shorts_excluded": [],
                "livestream_excluded": [],
                "title_transforms": [],
                "description_transforms": [],
                "total_in_feed": 0,
                "new_eligible": 0,
            }
            if ctx.collector
            else None
        )
        return await source.pull(effective_fc, seen, ctx.session, filter_log=filter_log), filter_log

    results = await asyncio.gather(*[_fetch_one(fc) for fc in feed_cfgs], return_exceptions=True)

    fetch_map: dict[str, object] = {}
    filter_log_map: dict[str, dict] = {}
    for fc, item in zip(feed_cfgs, results):
        if isinstance(item, Exception):
            log.error("Feed fetch failed for %s: %s: %s", fc["url"], type(item).__name__, item)
            continue
        pull_result, filter_log = item
        fetch_map[fc["url"]] = pull_result
        if filter_log is not None:
            filter_log_map[fc["url"]] = filter_log

    return fetch_map, filter_log_map


def _collect_tagged_items(
    feed_cfgs: list[dict],
    fetch_map: dict[str, object],
    filter_log_map: dict[str, dict],
    ctx: RunContext,
    task_cfg: dict,
) -> tuple[list[Item], dict[str, list[Item]]]:
    """Tag new items from each feed with display metadata; record feed stats to collector."""
    analysis_limit = ctx.collector.limit if (ctx.analysis and ctx.collector) else 0
    items_per_feed: dict[str, list[Item]] = {}
    all_new_items: list[Item] = []
    for fc in feed_cfgs:
        url = fc["url"]
        pull_result = fetch_map.get(url)
        if pull_result is None:
            items_per_feed[url] = []
            continue
        feed_items = pull_result.new_items
        if analysis_limit > 0:
            feed_items = feed_items[-analysis_limit:]
        items_per_feed[url] = feed_items

        if ctx.collector:
            fl = filter_log_map.get(url, {})
            ctx.collector.record_feed(
                url=url,
                name=fc.get("name") or url,
                total_in_feed=fl.get("total_in_feed", 0),
                new_eligible=fl.get("new_eligible", 0),
                after_limit=len(feed_items),
                url_excluded=fl.get("url_excluded", []),
                title_transforms=fl.get("title_transforms", []),
                description_transforms=fl.get("description_transforms", []),
            )

        feed_color = parse_color(
            layer_dict(ctx.config.get("discord"), get_discord_cfg(task_cfg), fc.get("discord")).get(
                "color"
            )
        )
        feed_skip_image = bool(
            resolve_scoped(
                "ignore", ctx.config, task_cfg, fc, youtube=is_youtube_feed_url(url)
            ).get("image")
        )
        feed_curate_cfg = fc.get("curate")
        feed_curate_skip = (
            bool(feed_curate_cfg.get("skip")) if feed_curate_cfg is not None else False
        )
        feed_inbox = fc.get("inbox") or {}
        feed_meta = {
            "color": feed_color,
            "skip_image": feed_skip_image,
            "curate_skip": feed_curate_skip,
            # Per-feed inbox overrides: the item-level priority/level/tags push.inbox reads.
            **{k: feed_inbox[k] for k in ("priority", "level", "tags") if feed_inbox.get(k)},
        }
        all_new_items.extend(
            [dc_replace(item, meta={**item.meta, **feed_meta}) for item in feed_items]
        )
    return all_new_items, items_per_feed


async def _summarize_stage(
    all_new_items: list[Item],
    items_per_feed: dict[str, list[Item]],
    feed_cfgs: list[dict],
    fetch_map: dict[str, object],
    ctx: RunContext,
    task_summarize,
    curate_language: str | None = None,
) -> list[Item]:
    """Build per-item summarize config and run summarize_items; returns updated items.

    A summary's language is the feed's `summarize.language`, else the task's, else
    `curate_language` (the task's explicitly set curate language, so its summaries, ledger
    and digest share one language and items match ledger topics by their words), else
    none: the summary mirrors the source.
    """
    cfg_by_id: dict[str, tuple[str | None, str | None]] = {}
    languages_by_id: dict[str, list[str]] = {}
    global_languages = (ctx.config.get("summarize") or {}).get("languages")
    task_languages = task_summarize.get("languages") if isinstance(task_summarize, dict) else None
    task_lang = task_summarize.get("language") if isinstance(task_summarize, dict) else None
    for fc in feed_cfgs:
        url = fc["url"]
        if fetch_map.get(url) is None:
            continue
        feed_summarize = fc.get("summarize")
        active = feed_summarize if feed_summarize is not None else task_summarize
        if not active:
            continue
        feed_lang = feed_summarize.get("language") if isinstance(feed_summarize, dict) else None
        sum_lang = feed_lang or task_lang or curate_language  # None → mirrors the source
        sum_instructions = active.get("instructions") if isinstance(active, dict) else None
        # Preferred YouTube transcript languages: feed → task → global.
        feed_languages = (
            feed_summarize.get("languages") if isinstance(feed_summarize, dict) else None
        )
        languages = next(
            (x for x in (feed_languages, task_languages, global_languages) if x is not None),
            None,
        )
        for item in items_per_feed.get(url, []):
            cfg_by_id[item.id] = (sum_lang, sum_instructions)
            if languages is not None:
                languages_by_id[item.id] = languages

    to_summarize = [it for it in all_new_items if it.id in cfg_by_id]
    if not to_summarize:
        return all_new_items
    summarized = await summarize_items(
        to_summarize,
        cfg_by_id,
        ctx.llm.summarize,
        collector=ctx.collector,
        analysis=ctx.analysis,
        languages_by_id=languages_by_id,
    )
    by_id = {it.id: it for it in summarized}
    return [by_id.get(it.id, it) for it in all_new_items]


def _ledger_detail(tid: str, update: CoverageUpdate, entry: dict | None) -> Detail:
    """What the ledger knew of a digest topic before this run, and its state after."""
    if entry is None:
        head = f"New topic `{tid}`, first covered now."
    else:
        times = entry.get("frequency", 0)
        head = (
            f"Continues `{tid}`: covered {times} time{'s' if times != 1 else ''} since "
            f"{str(entry.get('first_seen', '?'))[:10]}, last on {str(entry.get('last_seen', '?'))[:10]}."
        )
    return Detail("Ledger", f"{head}\n\nState now:\n{update.state.strip()}")


def _why_detail(
    citations: list[int], cite_map: dict[int, Citation], by_url: dict[str, Item]
) -> Detail | None:
    """Why a digest topic was sent: the curate reason of each item it cites, by source when
    there are several. None when none of them has one."""
    reasons: list[tuple[str, str]] = []
    for gid in citations:
        cite = cite_map.get(gid)
        item = by_url.get(cite.url) if cite and cite.url else None
        reason = (item.filter_reason or "").strip() if item else ""
        if reason and all(r != reason for _, r in reasons):
            reasons.append((cite.source, reason))
    if not reasons:
        return None
    if len(reasons) == 1:
        return Detail("Why", reasons[0][1])
    return Detail("Why", "\n".join(f"- {source}: {reason}" for source, reason in reasons))


def _select_passing(
    curate_result: CurateResult | None,
    all_new_items: list[Item],
    *,
    explain: bool,
    ledger: Iterable[dict] = (),
) -> tuple[
    list[Item],
    list[Item],
    list[MemoryParagraph] | None,
    dict[int, Citation],
    list[CoverageUpdate] | None,
]:
    """Pick items to post and substitute body text. Returns
    (passing, all_annotated, memory_paragraphs, cite_map, coverage). The digest briefing
    (memory_paragraphs) is derived from this run's coverage updates, one paragraph per
    topic, each carrying the ledger id `apply_coverage` will give it (`ledger` is the active
    ledger, before this run) and its details: "Why", the curate reasons of the items it cites,
    then "Ledger", whether the topic is new, and if not, its history and full latest state."""
    if curate_result is not None:
        passing = [it for it in curate_result.items if it.filter_pass is not False]
        if explain:
            passing = [
                dc_replace(it, body=it.filter_reason or it.summary or lead(it.body))
                for it in passing
            ]
        else:
            passing = [dc_replace(it, body=it.summary or lead(it.body)) for it in passing]
        memory_paragraphs = None
        if curate_result.coverage:
            entries = {e["id"]: e for e in ledger if e.get("id")}
            by_url = {it.url: it for it in passing if it.url}
            known = set(entries)
            memory_paragraphs = []
            for c in curate_result.coverage:
                tid = topic_id(c, known)
                known.add(tid)
                memory_paragraphs.append(
                    MemoryParagraph(
                        text=c.update or c.state,
                        citations=c.citations,
                        section=c.section,
                        topic=tid,
                        label=c.label,
                        details=tuple(
                            d
                            for d in (
                                _why_detail(c.citations, curate_result.cite_map, by_url),
                                _ledger_detail(tid, c, entries.get(tid)),
                            )
                            if d
                        ),
                    )
                )
        return (
            passing,
            curate_result.items,
            memory_paragraphs,
            curate_result.cite_map,
            curate_result.coverage,
        )
    passing = [dc_replace(it, body=it.summary or lead(it.body)) for it in all_new_items]
    return passing, all_new_items, None, {}, None


def _explicit_curate_language(curate_cfg: dict | None, config: dict) -> str | None:
    """The language a curated task's curation writes in, when set (task, then global);
    None for an uncurated task or one left on the EN-US default."""
    if not curate_cfg:
        return None
    return curate_cfg.get("language") or (config.get("curate") or {}).get("language") or None


def _other_topics(state: dict, task_name: str) -> list[tuple[str, dict]]:
    """Every other task's active coverage topics, as (task name, topic)."""
    return [
        (name, entry)
        for name, ts in state.get("tasks", {}).items()
        if name != task_name and isinstance(ts, dict)
        for entry in (ts.get("coverage") or {}).get("ledger", [])
        if entry.get("id")
    ]


async def process_feed_task(task_cfg: dict, state: dict, ctx: RunContext) -> dict:
    """Pull RSS feeds, optionally summarize/curate, push to the task's targets. Returns {task_name: task_state}."""
    task_name = task_cfg["name"]
    curate_cfg = task_cfg.get("curate") or None
    explain = bool(curate_cfg.get("explain")) if curate_cfg else False
    if ctx.analysis and curate_cfg:
        explain = True
    kind = task_kind(task_cfg)
    task_summarize = task_cfg.get("summarize", kind == "digest")

    with ctx.capture_task(task_name, kind):
        feed_cfgs = [fc for fc in get_feeds(task_cfg) if fc.get("url")]
        if ctx.analysis and ctx.collector and ctx.collector.limit_feeds > 0:
            feed_cfgs = feed_cfgs[: ctx.collector.limit_feeds]
        task_state = state.get("tasks", {}).get(task_name, {})
        feeds_state = task_state.get("feeds", {})

        # Per-feed period gating: a feed with its own `period:` is only fetched when
        # its own clock has elapsed; the rest pass through with their state untouched.
        # Bypassed for forced (--task) and analysis runs, and for digest (which posts
        # all feeds together and rejects per-feed period at validation).
        if not ctx.analysis and not ctx.force and kind != "digest":
            task_period = parse_period(task_cfg.get("period", DEFAULT_PERIOD))
            feed_cfgs = due_feeds(feed_cfgs, feeds_state, task_period, datetime.now(UTC))

        prev_coverage = task_state.get("coverage", {}) if curate_cfg else {}

        # --- Pull ---
        source = RSSSource(ctx.max_age_seconds)
        fetch_map, filter_log_map = await pull_feeds(source, feed_cfgs, feeds_state, ctx, task_cfg)

        # --- Tag with per-feed display metadata ---
        all_new_items, items_per_feed = _collect_tagged_items(
            feed_cfgs, fetch_map, filter_log_map, ctx, task_cfg
        )

        # --- Summarize ---
        if all_new_items:
            all_new_items = await _summarize_stage(
                all_new_items,
                items_per_feed,
                feed_cfgs,
                fetch_map,
                ctx,
                task_summarize,
                curate_language=_explicit_curate_language(curate_cfg, ctx.config),
            )

        # --- Curate ---
        curate_result: CurateResult | None = None
        if curate_cfg and all_new_items:
            curate_result = await curate_items(
                all_new_items,
                curate_cfg,
                ctx.llm.curate,
                language=curate_cfg.get("language") or ctx.language,
                ledger=select_ledger(prev_coverage.get("ledger", []), all_new_items) or None,
                rollups=prev_coverage.get("rollups") or None,
                related=select_related(_other_topics(state, task_name), all_new_items) or None,
                collector=ctx.collector,
                analysis=ctx.analysis,
                task_name=task_name,
            )

        passing, all_annotated, memory_paragraphs, cite_map, coverage = _select_passing(
            curate_result,
            all_new_items,
            explain=explain,
            ledger=prev_coverage.get("ledger", []),
        )

        ctx.record_push(len(passing))
        if ctx.analysis:
            return {}

        # --- Push ---
        push_ctx = PushContext(items=passing, memory=memory_paragraphs, cite_map=cite_map)
        failed_ids = await deliver(
            ctx, task_cfg, push_ctx, task_name, mode="digest" if kind == "digest" else "items"
        )
        if failed_ids is None:
            return {}

        # --- State update ---
        return {
            task_name: build_feed_task_state(
                feed_cfgs=feed_cfgs,
                fetch_map=fetch_map,
                feeds_state=feeds_state,
                all_annotated=all_annotated,
                has_curate=bool(curate_cfg),
                failed_ids=failed_ids,
                prev_coverage=prev_coverage,
                coverage=coverage,
                task_name=task_name,
                cite_map=cite_map,
            )
        }


async def regenerate_feeds_state(config: dict, state: dict, ctx: RunContext) -> None:
    """Fetch all feeds and write current items into state without posting (--regenerate-state)."""
    now = utc_now_iso()
    source = RSSSource(ctx.max_age_seconds)
    for task_cfg in config.get("tasks", []):
        if task_kind(task_cfg) != "feeds":
            continue
        task_name = task_cfg.get("name")
        if not task_name:
            log.warning("Skipping feeds task with no name")
            continue
        task_state = state.setdefault("tasks", {}).setdefault(task_name, {})
        feeds_state = task_state.setdefault("feeds", {})
        for feed_cfg in get_feeds(task_cfg):
            url = feed_cfg.get("url")
            if not url:
                continue
            pull_result = await source.pull(feed_cfg, set(), ctx.session)
            if pull_result is None:
                log.warning("Failed to fetch %s, skipping", url)
                continue
            prev_seen = {
                item["url"]: item["first_seen"]
                for item in feeds_state.get(url, {}).get("items", [])
                if "first_seen" in item
            }
            for item in pull_result.current_items:
                item["first_seen"] = prev_seen.get(item["url"], now)
            feed_dict: dict = {"items": pull_result.current_items, "last_run": now}
            if pull_result.name:
                feed_dict["name"] = pull_result.name
            feeds_state[url] = feed_dict
            log.info("Regenerated %d items for %s", len(pull_result.current_items), url)
