# tasks/

Task orchestration: one `process_*_task(task_cfg, state, ctx)` coroutine per task kind. Each pulls from its source(s), pushes to the configured targets, and returns a `{task_name: task_state}` slice for `main.merge_task_results` — or `{}` when nothing should be persisted (failed pull/post, analysis dry-run), so the task retries on the next cron sweep.

## `context.py` — `RunContext` / `LLMHandles`

`RunContext` bundles everything that used to be threaded as individual kwargs: the shared `aiohttp.ClientSession`, the full global config dict, `LLMHandles` (the three globally-configured `ModelHandle`s: `curate`, `summarize`, `research`), the always-on `RunCapture` collector, the `analysis` flag, and `state_dir` (its `feedback_dir` is where the inbox targets log messages that ask for feedback; None in tests logs nothing). Built once in `main._async_main`; tests build it via `tests/conftest.make_ctx(session, ...)` with defaults.

Conveniences: derived properties `language` (global `curate.language` or `EN-US`), `max_age_seconds` (global `feeds.max_age_days`), `research_instructions`; `record_push(n)` (collector-guarded); `capture_task(name, kind)` context manager bracketing a task for the collector (replaces the begin/finally-finish boilerplate).

`analysis` controls dry-run, item/feed truncation, `reasoning=True` on adapter calls, and forcing `explain=True` on the curate prompt; the collector controls only what gets recorded.

## `due.py` — period due checks

- `DEFAULT_PERIOD` (1h), `PERIOD_GRACE` (60s).
- `is_due(feed_state, period, now)` — sliding-window for `m`/`h`, calendar-aligned (local date / ISO week) for `d`/`w`.
- `_feed_period(fc, task_period)` — a feed's effective period: its own `period:` if set, else the task period.
- `due_feeds(feed_cfgs, feeds_state, task_period, now)` — the subset of feed cfgs whose effective period elapsed.
- `task_is_due(task_cfg, task_state, period, now)` — task-level `last_run` for research/realestate/weather/finance; "any feed due at its own period" (`due_feeds`) for feed tasks, so a task wakes on the shortest of its feeds' periods.

## `__init__.py` — public surface

Re-exports the processors plus `processor_for(kind)` (the kind→processor dispatch table used by `main._collect_due_tasks`; unknown kinds fall through to `process_feed_task`).

## Per-kind processors

- `feeds.py` — `process_feed_task`: pull (only) the due feeds concurrently (`pull_feeds`, which resolves the scoped `ignore`/`skip`/`description`/`title` blocks via `config.scope.resolve_scoped` and injects them into the feed cfg), tag items with display meta (`color`, `skip_image`, `curate_skip`, and the feed's `inbox` overrides `priority`/`level`/`tags`), then `process.summarize_items` → `process.curate_items` → `delivery.deliver` (mode `digest` or `items`) → `feed_state.build_feed_task_state`. Feed list is narrowed to `due.due_feeds` (per-feed `period:` override) unless analysis/`ctx.force`/digest. The digest's `MemoryParagraph`s are one per coverage update, each with its `label` and the ledger `topic` id `feed_state.apply_coverage` will give it (`feed_state.topic_id`, against the prior ledger). Also `regenerate_feeds_state` (the `--regenerate-state` mode).
- `feed_state.py` — `merge_feed_state` (per-feed item merge: stamp `first_seen`, carry summary/filter annotations, drop failed posts) and `build_feed_task_state` (all feeds + the coverage ledger). `apply_coverage(prev_coverage, coverage, now_iso) -> {"ledger", "rollups"}` upserts this run's topic updates: each `CoverageUpdate` continues an existing topic (id matched via `continues`, or a slug collision) — bumping `frequency`, refreshing `state`/`last_seen` — or seeds a new one; the active ledger is capped at `LEDGER_MAX_TOPICS`=60. Code owns `frequency`/timestamps so the trajectory bar reads a real count. Topics dormant past `LEDGER_ACTIVE_DAYS`=21 fold into per-month `rollups` buckets (top `ROLLUP_MAX_PER_PERIOD`=15 by frequency, last `ROLLUP_MAX_MONTHS`=6) — the long-horizon cutoff-gap backdrop.
- `research.py` / `weather.py` / `finance.py` — thin wrappers around their `pull/` sources; all three post via `delivery.deliver_text`. Weather owns the smart-mode climate cache read/refresh; finance threads monitor state through the cfg (`_state_tickers` in, `_new_state_tickers` out) and persists state even on zero alerts so baselines advance.
- `realestate.py` — `process_realestate_task`: per-url state (`realestate[<url>]: {items, last_run}`), `__legacy__` dedup bucket, push via `delivery.deliver` (mode `items`). Not captured by the collector and skipped in analysis mode.
- `delivery.py` — the one push step every kind uses. `notify_targets(task_cfg)` lists the task's `discord`/`inbox` targets in push order (`main._collect_due_tasks` skips a task with none). `deliver(ctx, task_cfg, push_ctx, name, mode=)` picks each target's class by `mode` (`items`: embed/markdown per `discord.format`, inbox item, file item; `text`: Discord text, inbox item, file item; `digest`: the three digest targets), adds the global `inbox` block to the cfg as `_global_inbox` (inbox url/token defaults) and `ctx.feedback_dir` as `_feedback_dir`, posts to the primary (first notifying target), then to the rest with only the items the primary delivered, catching their errors. Returns the primary's failed items (url, or id for a url-less one), or `None` when state must not be saved (the primary raised — a refused digest, say). `deliver_text(ctx, task_cfg, items, name, retry=True) -> bool` wraps `mode="text"` for research/weather/finance: a report the primary failed to post returns False, so weather and finance save no state and post again next run (same item id, so the inbox key replaces rather than repeats). Research passes `retry=False`: a retry would re-run the whole loop, and the answer is already in the run's eval trace.
