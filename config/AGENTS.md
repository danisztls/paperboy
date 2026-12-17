# config/

Config loading, primitives/accessors, and validation. `__init__.py` only re-exports; the code lives in three modules:

## `loader.py`

- `load_config(path)` — reads JSON when the file ends in `.json`, YAML otherwise (so `config.yaml.template` loads as written); YAML supports `!secret <key>` resolved against a sibling `secrets.yaml`.
- A top-level `include:` (a path or list of paths, globs allowed, relative to the config's directory) is consumed here, not by the schema: each matched file is a plain list of tasks (same `!secret` loader), appended after the inline `tasks:` in pattern order, each glob's matches sorted. A literal path that doesn't exist, or a file that isn't a list, raises `ValueError`. The key is popped, so `_Config` never sees it.

## `values.py` — primitives and raw-dict accessors

- `Period` dataclass + `parse_period`, `parse_color`.
- `task_kind` (returns explicit `kind:` key if present; otherwise infers from the `pull` list: `realestate`/`research`/`weather`/`finance` item → that kind, a `release` item → `releases`, else feeds).
- Accessors over raw config dicts: `get_feeds` (expands `youtube` and `hackernews` sugar), `get_realestate_cfgs`, `get_discord_cfg`, `get_inbox_cfg`, `get_research_cfg`, `get_weather_cfg`, `get_finance_cfg`, `get_release_cfgs`, `get_file_path`, `get_api_key_for_provider`.
- `is_youtube_feed_url` (URL-prefix test gating the `youtube:` scope).

## `schema.py` — Pydantic validation

- `validate_config(config)` — validates the full config against `_Config`, returns a list of error strings. A task's location is printed by its name (`tasks[news].pull`), not its index, since tasks may come from several files. `_Config` rejects duplicate task names (state is keyed by name).
- `period` is a task-level key (`_Task.period`) **and** an optional per-feed override on `_PullFeedItem`/`_PullYouTubeItem` (same `_Period` grammar). `_Task._check_task` rejects per-feed `period:` on `kind: digest` tasks.
- A finance monitor rule (`_PullFinanceMonitorRule`) needs at least one of `delta`, `day_delta`, `price`; both deltas must be positive.
- Releases: `_PullReleaseItem` (`repo` as `owner/name`, `name`, `prereleases`, `match` regex on the tag, `context` (how the reader uses it, for the triage and the digest), `instructions`, and an `inbox` block — the feeds' `_FeedInbox` — for its messages' tags and its digest's priority/level) and the task-level `_TaskReleases` block (`digest` period, `urgent` bool or criteria string, `instructions`). `_check_task` rejects mixing `release` with other pull types, a repeated repo, and a `releases` block without release items.
- `fred` (global `_GlobalFred`, `api_key`): the FRED key for the finance `macro: [us]` report.
- Inbox settings: `level` anywhere is `_InboxLevel`: a word of up to 24 characters, or `_InboxLevelSpec` (`name`, `tone`, `icon`; a name or a tone), passed to the inbox as written. The push block `_PushInboxItem` (`channel`, `url`, `token`, `priority`, `level`, up to 9 `tags`: a list, or a mapping of group to list, group names lowercase as the inbox has them), the global `_GlobalInbox` (`url`, `token`, `ops_channel`), and a per-feed `_FeedInbox` on `_PullFeedItem`/`_PullYouTubeItem` (`priority`, `level`, up to 8 `tags`) that overrides the task's for that feed's items (digests ignore it). Tags are one word of up to 32 characters (`_InboxTags`).
- Global LLM config is split into four top-level sections: `llm` (API keys only, under `llm.api_key`) and `curate` / `research` / `summarize` (each can carry its own `model` spec). Task/feed-level `curate.model` etc. override the matching global section. `summarize.languages` (preferred YouTube transcript languages, passed to vascod) resolves feed `summarize.languages` → task → global `summarize.languages`, independently of the `summarize` dict's `instructions` (which a feed dict replaces wholesale). A summary's `language` resolves feed → task → the task's `curate.language` (task, then global, only when set and only on a curated task) → none, which mirrors the source: a curated task's summaries, ledger and digest share one language, so its items match ledger topics by their words (`tasks/feeds._summarize_stage`).
- Model specs are verbose dicts: `{provider, name, reasoning?}` where provider ∈ `{deepseek, gemini, anthropic, claude_cli}` and reasoning ∈ `{off, low, medium, high}` (absent = off). `anthropic` calls the Claude API (key from `llm.api_key.anthropic` or `$ANTHROPIC_API_KEY`). `claude_cli` shells out to the local `claude` CLI (Claude Code) and reuses its login by default — set `llm.api_key.claude_cli` only to opt into direct API billing.
- The Pydantic `ModelSpec` model validates each entry against `providers/llm/models.json` — unknown model names log a warning; setting `reasoning: low|medium|high` on a model whose registry entry has `thinking: false` is a hard error.
- `resolve_model_specs(spec)` returns `list[ModelSpec]` from either a single dict or a list (list = fallback chain, tried in order).

## `youtube` pull source — sugar over `feed`

A `pull: - youtube: {channel_id, name?, …}` item is **not** a separate `Source`. `get_feeds` expands it via `_youtube_to_feed` into a normal `feed` dict — the URL is built from `channel_id` as `https://www.youtube.com/feeds/videos.xml?channel_id=<id>` (byte-identical to the verbose form, so feed state keyed by url is preserved). All five `get_feeds` callers (processing, due-checks, regen-state, stats) and the whole RSS pipeline therefore work unchanged; `task_kind` returns `feeds` for a youtube-only task. `_PullYouTubeItem` has full feed parity (`discord`, `ignore`, `skip`, `description`, `title`, `summarize`, `curate`) with `channel_id` replacing `url`; `_youtube_to_feed` carries every key through unchanged (no key lifting). The entry is itself a YouTube feed, so its `ignore`/`skip` apply directly and the global `youtube:` scope merges in.

## `hackernews` pull source — sugar over `feed`

`pull: - hackernews: {points?, name?, …}` expands in `get_feeds` via `_hackernews_to_feed` into a feed whose URL is the Algolia HN Search API query for the newest stories with at least `points` votes (`pull.hackernews.api_url`, default `HACKERNEWS_DEFAULT_POINTS` 20) and whose `name` defaults to "Hacker News". `_PullHackerNewsItem` has the same feed parity as `_PullYouTubeItem`. Feed state is keyed by that URL, so changing `points` starts a new feed state.

A feed's `match` (`_PullFeedItem`, a regex checked at validation) keeps only entries whose URL matches; see `pull/AGENTS.md` for sitemaps.

**Naming:** `youtube` is used in two distinct schema positions — the _pull source_ (`pull: - youtube:`, model `_PullYouTubeItem`) and the _scope block_ (`youtube: {ignore, skip}` at global/task/feed, model `_YouTube`, applied only to YouTube feeds via `is_youtube_feed_url`). Different models, different locations; not a conflict.

## `scope.py` — layered config resolution

`layer_dict(*blocks)` is **the** primitive for settings that can be set at more than one scope (global → task → feed), each more specific scope overriding the broader one per leaf key. It shallow-merges the blocks in low→high precedence order, skipping non-dict (`None`/absent) blocks so callers can pass `cfg.get("ignore")` directly.

Callers extract each scope's block themselves, because accessors differ — e.g. the task-level Discord block lives under `push[].discord` (`get_discord_cfg`), not `task["discord"]`:

```python
color = parse_color(
    layer_dict(global_cfg.get("discord"), get_discord_cfg(task_cfg), fc.get("discord")).get("color")
)
```

Used in `tasks/feeds.py` for `ignore`, `skip`, `description`, `title` (all via `resolve_scoped`), and `discord` (`.color`). `resolve_scoped(key, …, youtube=bool)` adds the YouTube-scope layers: for a feed where `is_youtube_feed_url(url)` is true it interleaves the global/task `youtube.<key>` blocks at the matching precedence, so a global `youtube.ignore.description` is overridable per task/feed. `language` is the deliberate exception — it is sourced from different parent blocks at different scopes (`curate.language` globally vs feed-level) and doesn't reduce to one keyed merge, so it stays a `RunContext.language` property read at the curate call site.

## `config.yaml.template`

Canonical reference for all supported config keys and defaults.

Any change that adds, removes, or renames a config key must also update the Pydantic model in `schema.py` so validation stays in sync.
