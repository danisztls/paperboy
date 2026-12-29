# AGENTS.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A personal notifier that posts to a notification inbox (and, for small use cases, Discord webhooks) on a cron schedule. Supported task types:

- **RSS** — polls feeds, posts each new entry as its own message, tracks seen entries. A `youtube` pull item is sugar over `feed` (`config.get_feeds` builds the `videos.xml?channel_id=<id>` URL from `channel_id`); everything downstream treats it as a feed. A `hackernews` pull item is the same kind of sugar (HN stories over a vote threshold, from the Algolia HN Search API), and a feed URL may also be an XML sitemap (Google News or plain, narrowed by the feed's `match` regex); `pull/AGENTS.md`.
- **Digest** — like RSS but all passing entries are collected into one briefing paragraph per topic: posted to the inbox as one message per topic, to Discord as a single text message (split on its 2000-char limit, `[Title](<url>)` to suppress link previews). No OG image fetching.
- **Real-estate** — structured listings from real-estate portals. vasco's `realestate` adapter fetches (HTTP-first, auto-escalating to Camoufox browser on bot-blocked sites) and parses the source portal (vivareal) into normalized listing dicts; paperboy maps those to `Item`s and applies its own policy (`min_area_per_room`, `max_items`, dedup).
- **Research** — an agentic loop over vasco's real search + `fetch`/`extract` (via vascod): the LLM searches, reads promising pages, then synthesizes a cited plain-text answer. DeepSeek primary, Gemini fallback. No provider `web_search`.
- **Weather** — fetches the daily forecast from Open-Meteo (no API key) and posts a `wttr.in`-style text report. `kind: smart` switches to a signal-only variant gated by σ-based anomaly thresholds against climate normals + past 7 days.
- **Releases** — GitHub releases (`pull: - release: {repo}`, read from the REST API). Release notes are broken into changelog lines keyed by pull request, so cumulative notes report each change once. Each run keeps the new lines as pending and posts the ones an LLM triage flags as urgent right away; on the `releases.digest` cadence everything pending is summarized into one message per repo, tagged by the repo's `inbox.tags` and its name (inbox group `project`).
- **Finance** — pulls quotes from yfinance (sync lib wrapped in `asyncio.to_thread`). Detected by `pull` containing a `finance` item with exactly one of three sub-keys: `report` (periodic snapshot), `monitor` (intraday alerts on deltas + price-band crossings) or `macro` (a country's policy rate, inflation and market expectations from open central-bank/statistics APIs, `pull/macro.py`; `br` from BCB and IBGE, `us` from FRED with the global `fred.api_key`). User writes yfinance symbols verbatim (no alias map).

Each task can push to any combination of targets. Supported targets: `inbox` (a notification inbox's publish API, see `push/AGENTS.md`; the main target), `discord` (webhook; an adapter for small use cases), `file` (local markdown or JSONL file — extension decides). A task needs `inbox` or `discord`; the first of those listed in its `push` block is the **primary** (its failures are retried next run), every other target is best effort and only receives what the primary delivered (`tasks/delivery.py`).

Intended to be run on a cron, not as a long-lived process.

## Commands

The project uses `uv` (see `uv.lock`, `.python-version` pinning Python 3.14).

- Run: `uv run main.py` (reads `~/.config/paperboy/config.yaml`, writes state to `~/.local/share/paperboy/state.json`)
- Run with explicit config: `uv run main.py --config config.yaml` (state defaults to `<config_dir>/state.json`)
- Run one task by name, ignoring period/last_run: `uv run main.py --task "world-news"`
- Verbose output: add `--verbose` to any invocation
- Validate config and exit: `uv run main.py --validate`
- Migrate state to current schema version: `uv run main.py --migrate`
- Clean stale state entries and exit: `uv run main.py --clean`
- Print a rich-formatted summary of state.json: `uv run main.py --stats`
- Summarize a YouTube video to stdout: `uv run main.py --summarize <url>`
- Print article text or YouTube transcript to stdout without summarizing: `uv run main.py --get-content <url>`
- Sync deps: `uv sync`
- Format: `uv run ruff format .`
- Lint: `uv run ruff check --fix .`
- Run tests: `uv run pytest`
- Run benchmark: `uv run benchmark/` (reads `benchmark/config.yaml`, writes JSON to `benchmark/results/`)
- Inspect a run with chain-of-thought + ELI5 filter reasons (extra tokens, dry-run): `uv run main.py --analysis --task <name>`
  - `--analysis-limit-items N` (default 7, 0 = unlimited): cap entries per feed
  - `--analysis-limit-feeds N` (default 7, 0 = unlimited): cap feeds per task
  - `--human`: render rich/human-readable output to stdout instead of JSON

After any implementation, run format then lint before finishing.

Commit when a change is done, without waiting to be asked, and commit atomically: one commit per self-contained change (code, tests and the `AGENTS.md` it touches together), splitting unrelated changes made in the same session into separate commits, down to the hunk where one file carries both.

Config is read from `$XDG_CONFIG_HOME/paperboy/config.yaml` (default `~/.config/paperboy/config.yaml`) and state is written to `$XDG_DATA_HOME/paperboy/state.json` (default `~/.local/share/paperboy/state.json`). Both paths can be overridden: pass `--config` and/or `--state`. Copy `config/config.yaml.template` and fill in webhook URLs and feed URLs. Tasks can be split across files with a top-level `include:` (e.g. `include: tasks/*.yaml`, one task list per file, relative to the config's directory); see `config/AGENTS.md`.

Logs are written to `<state_dir>/logs/<timestamp>.log` on every run. With `inbox.ops_channel` set, the ERROR lines of a run are also posted to the inbox as one message, with each error's traceback and the lines logged before it as details (`push/ops.py`). Only errors that need a fix go at once: a transient one (a timeout, a dropped connection, a 5xx, a yfinance hiccup; `transient.py`) is held back until the same failure has lasted 6 hours over 3 runs, its streak kept in `<state_dir>/ops.json`. When logging an ERROR that may pass on its own but carries no network exception, pass `extra=TRANSIENT` (or `extra={"transient": transient_status(status)}` for an HTTP status), and keep what failed (a URL, a ticker) in the message's arguments, so its key stays the same from run to run.

Feedback (like/dislike and a note on every task's inbox messages) is collected at the start of every run into `<state_dir>/feedback/answers.jsonl`, joined with what paperboy logged when posting (`feedback/sent.jsonl`), one answer per message. It's a to-do list: an answer is deleted once acted on (the read cursor lives apart, in `feedback/cursor.json`). Nothing in the code uses it yet (`push/AGENTS.md`, `TODO.md`).

Eval traces (every LLM call's prompt, response, tokens, latency, optional reasoning; for length-budgeted text, the sentences past the floor with what each adds) are written to `<state_dir>/evals/<task_name>/<run_iso>.jsonl` on every run — one record per LLM call. No rotation policy ships yet; clean up manually if disk pressure becomes an issue.

Scheduling units live in `contrib/systemd/` and are installed with `systemctl --user link` (not copied) so the repo is the single source of truth — a copied unit drifts silently, which is exactly how `paperboy.service` came to gate on a vascod socket path that had moved. `ExecStartPre` in `paperboy.service` duplicates the socket path from `process/_vasco.py:_socket_path()`; **change both together**. Editing a unit requires `systemctl --user daemon-reload` to take effect.

## Architecture

Slim root modules (`main.py`, `logsetup.py`, `pipeline.py`, `stats.py`, `util.py`) plus subpackages; orchestration lives in the `tasks/` package. The execution model is a **pull → process → push** pipeline, with always-on capture writing every LLM call's I/O to disk:

```
Source.pull()  →  process.summarize_items() + process.curate_items()  →  Target.push()
```

### Root modules

- `main.py` — CLI entry point. Parses args, then dispatches: one-shot modes (`--validate`, `--stats`, `--summarize`, `--get-content`) or `_async_main` (lock file, config+state load, auto-migration, retention pruning, `--clean`/`--migrate`/`--regenerate-state`, or the normal run-due-tasks-in-parallel path). Builds one `RunContext` (shared `aiohttp.ClientSession`, full config, `LLMHandles`, always-on `RunCapture` collector, `analysis` flag) and hands every due task to `tasks.processor_for(kind)`. After tasks finish, captured LLM calls are flushed to `<state_dir>/evals/<task>/<run_iso>.jsonl`. `--analysis` reshapes the run into "expensive inspection mode" (reasoning on, ELI5 filter reasons, item/feed truncation, dry-run, render to stdout). Public helpers (tested): `merge_task_results`, `prune_old_files`.
- `logsetup.py` — logging configuration: journald / rich-tty / plain handlers picked by environment (`setup(verbose=)`), per-run DEBUG file log (`add_file_handler`), `APP_LOGGERS`, third-party noise silencing.
- `pipeline.py` — `Source` / `Target` ABCs and data types: `Item`, `PullResult` (with optional `name`), `CurateResult` (carries `coverage`), `CoverageUpdate` (topic ledger update + digest paragraph), `MemoryParagraph` (`text` + `citations: list[int]`, the digest-render type), `PushContext`. To add a source (e.g. Reddit, YouTube), implement `Source`. To add a target (Telegram, email), implement `Target` — no changes to task orchestration needed.
- `stats.py` — `print_stats(config, state)` builds a Rich table of per-task and per-source state (kind, period, last_run, estimated next_run, item counts) for `--stats` mode. Pure read-only: no network, no LLM, no state writes. `humanize_minutes` lives here (also used by `main._log_not_due`).
- `util.py` — `utc_now_iso()` (the second-precision ISO timestamp used throughout state).
- `transient.py` — tells an ERROR that may pass on its own from one that needs a fix (`classify`, `is_transient`, `transient_status`, the `TRANSIENT` log extra) and names what failed (`key`), for the ops report.
- `constants.py` — `USER_AGENT` (`paperboy`, the shared session's, so the inbox, Discord, GitHub, the HN Search API and the weather and finance APIs see who calls) and `BROWSER_USER_AGENT` (Firefox's, only for fetching feeds and YouTube watch pages, whose hosts turn machines away).

### Subpackages

Each has its own `AGENTS.md` with details:

- [`tasks/AGENTS.md`](tasks/AGENTS.md) — task orchestration: `process_*_task` per kind, `RunContext`, due checks
- [`pull/AGENTS.md`](pull/AGENTS.md) — source implementations (RSS, research, realestate, weather, finance)
- [`push/AGENTS.md`](push/AGENTS.md) — inbox, Discord and file target implementations
- [`process/AGENTS.md`](process/AGENTS.md) — curate (LLM), summarize (LLM), filter_heuristic (regex), vascod client
- [`providers/llm/AGENTS.md`](providers/llm/AGENTS.md) — provider adapters, `ModelHandle`, `ModelSpec` capability registry
- [`state/AGENTS.md`](state/AGENTS.md) — state I/O and schema migrations
- [`config/AGENTS.md`](config/AGENTS.md) — config loading and validation
- [`evals/AGENTS.md`](evals/AGENTS.md) — captured LLM-call traces
- [`tests/AGENTS.md`](tests/AGENTS.md) — test approach, fixtures, and what's covered
- [`benchmark/AGENTS.md`](benchmark/AGENTS.md) — standalone benchmark script

## State shape

State is keyed by task name under a top-level `"tasks"` key. Meta keys live at the top level:

```json
{
  "_version": 7,
  "_last_run": "<iso8601 utc>",
  "_last_clean": "<iso8601 utc>",
  "tasks": {
    "my-feeds": {
      "feeds": {
        "https://feed1.url": {
          "name": "Feed 1",
          "items": [
            {"url": "...", "title": "...", "source_date": "<iso8601 utc>", "first_seen": "<iso8601 utc>", "filter_pass": true, "filter_reason": "..."}
          ],
          "last_run": "<iso8601 utc>"
        }
      },
      "coverage": {
        "ledger": [
          {"id": "us-iran-war", "label": "US–Iran war & ceasefire", "state": "Latest factual state…", "first_seen": "<iso8601 utc>", "last_seen": "<iso8601 utc>", "frequency": 7,
           "log": [{"at": "<iso8601 utc>", "text": "What was new then", "sources": ["Feed name"], "urls": ["..."]}]}
        ],
        "rollups": [
          {"period": "2026-05", "topics": [{"id": "...", "label": "...", "state": "...", "frequency": 9}]}
        ]
      }
    },
    "world-news": {"last_run": "<iso8601 utc>"},
    "weather-smart": {
      "last_run": "<iso8601 utc>",
      "climate": {
        "month": "2026-05",
        "fetched_at": "<iso8601 utc>",
        "apparent_max_mean": 27.4, "apparent_max_std": 2.1,
        "apparent_min_mean": 17.8, "apparent_min_std": 1.8,
        "humidity_mean": 72.0, "humidity_std": 8.0
      }
    },
    "finance-monitor": {
      "last_run": "<iso8601 utc>",
      "tickers": {
        "AAPL": {"last_price": 220.50},
        "NVDA": {"last_price": 955.20, "band_side": "above", "day_open": 940.10, "day_steps": 1}
      }
    },
    "releases": {
      "last_run": "<iso8601 utc>",
      "last_digest": "<iso8601 utc>",
      "repos": {
        "owner/name": {
          "tags": ["v1.2.0", "v1.3.0"],
          "keys": ["pr:123", "t:bundles ublock origin 1 75 4"],
          "pending": [{"tag": "v1.3.0", "url": "...", "published": "<iso8601 utc>", "prerelease": false, "lines": ["Fix B in #124"]}]
        }
      }
    },
    "imoveis": {
      "last_run": "<iso8601 utc>",
      "realestate": {
        "https://www.vivareal.com.br/aluguel/...": {"last_run": "<iso8601 utc>", "items": [...]},
        "__legacy__": {"items": [...]}
      }
    }
  }
}
```

- `feeds` — per-URL state. `name` resolved from cfg → feed `<title>` → url. `items` is replaced on each successful fetch (bounded by feed length). `first_seen` stamped when an item is first seen and carried forward; `source_date` is the entry's original pubDate. `filter_pass` / `filter_reason` only present on items from tasks with a `curate` key.
- `coverage` — only on curated tasks (digest and non-digest alike; curation is identical, only presentation differs). `coverage.ledger` is a **topic-keyed** list: each entry is a topic the curator has covered, with `state` (latest factual state — the digest paragraph when a NEW topic is touched; continuing topics render the one-sentence `CoverageUpdate.update` delta instead, while the ledger keeps storing the full `state`), `frequency` (times covered, code-maintained), `first_seen`/`last_seen`, and `log`: its last 6 instalments, each dated, with what was new (the `update` delta, or the state for a new topic) and the feed names and URLs of the items it cited (absent on topics last touched before it existed; no migration). Step 3 of curate emits one `CoverageUpdate` per passing topic (continue an existing `id` or start a new one); `feed_state.apply_coverage` upserts them, bumps `frequency`, appends to `log`, evicts topics dormant past 60 days, and caps at 200. The ledger holds more than fits a prompt, so `process/recall.py` picks what each curate call sees within a fixed budget (about what the old 60-topic ledger cost): topics touched in the last 3 days, those whose words match this batch's items (with their history), then the rest by recency; plus other tasks' matching topics as related context, never deduped against. That selection is the Step-2 dedup + escalating-trajectory context (the bar reads `frequency` directly, tiered — freq 8+ passes only reversals/resolutions/ruptures — with a daily cap: a topic already touched today is held to the freq 8+ bar). Topics dormant past 60 days leave the active ledger and fold into `coverage.rollups` — per-month buckets keeping the top 15 topics by frequency, last 6 months. Rollups are the long-horizon "cutoff-gap" backdrop: fed to the model as `## Background` (significance + resurfacing context only — never deduped against). Replaces the old prose `memory` log (v7 migration drops it).
- `climate` — only on `kind: smart` weather tasks. Monthly cache (μ + σ for apparent max/min and daily-mean humidity over the current calendar month across the last `CLIMATE_NORMAL_YEARS` years). Refreshed on month rollover. Pre-σ caches (written before the σ rollout) are silently treated as stale (`apparent_max_std` absent) and force a single refetch.
- `tickers` — only on finance `monitor` tasks. Per-ticker `last_price` is the baseline for the next tick's delta check; `band_side` (`"in" | "above" | "below"`) is present only when the rule sets a `price:` band and gates band-crossing dedup. `day_open` / `day_steps` are present only when the rule sets `day_delta`: the session's open the move is measured from, and the signed multiple of `day_delta` already alerted for that session (a high-water mark; a different `day_open` means a new session and starts from 0). First-ever run for a ticker only records the baseline — no alert fires until the next tick. Report-mode finance tasks store only `last_run`.
- `repos` / `last_digest` — only on releases tasks. Per repo: `tags` already processed (last 200), `keys` of changelog lines already reported (`pr:<n>` or normalized text, last 5000), and `pending` — the releases since the last digest with only their unreported, non-urgent lines. A repo absent from state is seeded (tags and keys recorded, nothing pending). `last_digest` is the digest clock: the digest clears `pending` and advances it only once posted; urgent lines leave `pending` when posted.
- `realestate` — only on real-estate tasks (named `scrapers` in v4/v5; renamed in v6). Keyed by source `url` → `{items, last_run}`. Each successful source pull replaces its own `items` (bounded by listings on the page) and stamps its own `last_run`. Task-level `last_run` is the latest among sources. The `__legacy__` bucket (from the v3→v4 migration) contributes URLs to every source's `seen` set for dedup but is never written to; preserved by `--clean` so it can shrink only as URLs cycle out of other sources' coverage.
- Search tasks store only `last_run` directly under the task name key.
- `load_state` returns the parsed JSON as-is; absent or `null` `last_run` always means "due now".
- `_last_clean` (top-level) is reserved as a meta key (recognized by `state/migrate.py`) and appears in the template, but no code path currently writes it.
- Use `--migrate` to update an old state file to the current schema. Use `--regenerate-state` to rebuild from scratch.

## Config shape

See `config/config.yaml.template` — canonical reference for all supported keys and defaults.

Any change that adds, removes, or renames a config key must also update the corresponding Pydantic model in `config/__init__.py` so validation stays in sync.

## Conventions worth preserving

- Pushing goes through `tasks.delivery.deliver` for every task kind — don't call targets from a processor. Only the primary target's failures may hold back state; a secondary failure is logged and dropped so it can never cause the primary to re-post.
- A task's `name` is its lowercase id: the state key, the eval-trace folder, `--task`, the inbox `task` tag and message keys. What a message's header shows is `pretty_name` (any case and symbols), falling back to `name` (`config.task_title`); feed items are headed by their feed's name instead. Renaming a task means moving its state key; changing `pretty_name` doesn't.
- Errors posting one entry must not kill the run — `main.py` catches per-task exceptions, the gather uses `return_exceptions=True`.
- Targets are adapters: `Item`, `MemoryParagraph` and `PushContext` carry structured content, and each target renders it to its own format and limits (the inbox one message per item or digest topic, Discord embeds or text split at 2000 chars). Keep anything a single target needs inside that target's module. Each target paces its own posts: the inbox `PACE_SECONDS` apart, Discord 2 seconds (webhook rate limits).
- Don't add a sync HTTP path; feed fetching runs concurrently via the shared aiohttp session. Article content extraction (summarize step) is handled by `vascod` (the resident vasco daemon, sibling project) over a UNIX socket — paperboy is a thin client (`process/_vasco.py`), **not** a vasco library importer. vascod must be running (`systemctl --user status vascod.service`); a failed fetch returns `None` and the item is skipped this run. See `process/AGENTS.md`.
- Only update `last_run` on a successful feed fetch. A `None` from `Source.pull()` must short-circuit the state write so a transiently broken feed retries on the next cron tick rather than waiting `period` hours.
- LLM curate failures retry once after 10s; on second failure all items are treated as passing (fail-open).
- All feeds in a given RSS/digest task share one LLM curate call; items are sent grouped by source with monotonically increasing integer IDs across all feeds.
- `Item.meta` carries per-item display hints (e.g. `color`) set during the pull stage so the target doesn't need to re-resolve them from config. For the inbox: `priority` / `level` override the task's for that message (a feed's `inbox:` block sets them for its items; smart weather sets them on an anomaly), and `fields` (a flat dict) becomes the message's `meta`, `tags` (a list, or a mapping of inbox tag group to list) follow the task's configured tags and its name (group `task`), and `links` follow the item's URL. `details` (a list of `pipeline.Detail`, label and plain text: why it was sent and what it was made from, such as a release's changelog or a digest topic's history) are folded at the bottom of the message after the curate reason ("Why"); other targets ignore them. How it was made (model, tokens, latency, sentences past the length floor) is not a detail: it stays in the eval traces, since the reader found it noise. `heading: true` marks an item whose title is its heading: a target posting the body alone (Discord text) puts the title on top, so the body never repeats it.
- `Item.image` is the single-image path (RSS, og:image, search); `Item.images` is the multi-image path (real-estate sources). When both are set, `image` should be `images[0]`. `DiscordEmbedTarget` prefers `images`, capping at 4 (Discord's embed-merge limit) and degrading to a single embed when `Item.url` is missing. `InboxItemTarget` sends the same up to 4 as the message's `images`; `ignore.image` suppresses both.
- Feed-level `curate.skip: true` short-circuits the LLM curate call for that feed only — items always pass. Useful for trusted, low-volume feeds where the curate cost isn't justified. Other feeds in the same task still get curated normally.
- Heuristic per-feed processing is four layered blocks resolved global→task→feed by `config.scope.resolve_scoped` (over `layer_dict`): `ignore` (omit a FIELD — `image`, `description`), `skip` (omit an ENTRY — `shorts`, `livestreams`, `url_contains`), and `description`/`title` (regex transforms `remove`/`extract`/`replace` via `process.filter_heuristic.apply_regex`). The `youtube:` scope block reuses the `ignore`/`skip` vocabulary but applies **only to YouTube feeds** (gated by `is_youtube_feed_url`), so e.g. a global `youtube.ignore.description: true` clears every YouTube description without touching other feeds. `skip.shorts` is a free `/shorts/` URL check; `skip.livestreams` fetches each new `/watch` page directly (not via vascod, which returns transcripts) to read `"isLiveContent"` — fail-open, runs last on survivors of the cheaper filters; both self-gate to YouTube URLs. See `pull/AGENTS.md`.
- `--analysis` forces reasoning on (passes `reasoning=True` to every adapter), overriding any per-spec `ModelSpec.reasoning` value. Normal cron runs honor the per-spec value. `ModelHandle.reasoning_for(analysis)` (`providers/llm/base.py`) encodes this precedence.
- `period`'s suffix decides the comparison kind, not just the magnitude: `Nm`/`Nh` are sliding-window durations (`(now - last) >= period`), while `Nd`/`Nw` are calendar-aligned and fire on the next sweep after the local date / ISO week has advanced. `parse_period` returns a `Period` dataclass (`config.Period`); `is_due` in `tasks/due.py` branches on `period.is_calendar`. Calendar units use system local time (`dt.astimezone()`) so morning cron sweeps fire as soon as the date rolls over.
- A feed may carry its own `period:` overriding the task period (`tasks.due.due_feeds`); absent → it inherits the task period (itself defaulting to `DEFAULT_PERIOD` 1h). The task wakes on the **shortest** of its feeds' periods (`task_is_due` is "any feed due at its own period"), and `process_feed_task` fetches only the feeds whose own clock elapsed — not-due feeds keep their prior state (incl. `last_run`) untouched because `build_feed_task_state` only overwrites the feeds it processed. Bypassed for `--task` (`RunContext.force`) and `--analysis`. **Digest tasks reject per-feed `period:`** (validation error) and never get per-feed gating — a digest posts all feeds in one message, so cadences can't be split.
- The project is AGPL-3.0-only. Every `.py` file starts with the two-line SPDX header (`SPDX-FileCopyrightText` + `SPDX-License-Identifier`), before the module docstring and after any shebang. New Python files must carry it.
- Config examples and templates are deliberately anonymized — no real personal locations, neighborhoods, portals, or paths into private notes. Keep example values generic.
- When changing architecture (new/renamed modules, classes, or functions), CLI flags, config keys, or state shape, update the relevant `AGENTS.md` in the same commit — root for cross-cutting changes, subpackage `AGENTS.md` for local ones. The existing rule about config-key changes updating the Pydantic model is the same idea, extended to docs.
