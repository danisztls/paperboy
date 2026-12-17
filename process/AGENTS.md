# process/

Between-pull-and-push processing stages.

## `curate.py` — LLM-based feed entry classifier

- `curate_items(all_items, curate_cfg, handle, ...)` — the full curate stage over `Item`s: builds the grouped payload (by source, monotonically increasing int IDs), calls `curate_entries`, retries once after 10s, decodes verdicts back onto the items (`filter_pass`/`filter_reason` via `dataclasses.replace`), and returns a `pipeline.CurateResult` (annotated items + `coverage` updates + cite_map). Takes the current coverage as `ledger=` (active topics, for dedup/trajectory) and `rollups=` (aged month backdrop) context. **Fail-open**: a second LLM failure returns all items as passing. Takes a `providers.llm.ModelHandle` and the always-on collector.
- `curate_entries(items, curate_cfg, ...)` classifies the already-built payload via `adapter.complete_structured(payload, FilterDecisions, ...)` — each adapter calls the provider's native structured-output API and validates the returned JSON against the model.
- `curate_entries_agentic(...)` — the corroboration path, used when `curate.corroborate.enabled` is set. Seeds one conversation with `[criteria+items]` (a cache-stable prefix), then loops: each turn the LLM emits a `CurateAction` (`search`/`finish`) via `complete_structured(messages=...)`; `search` queries fan out concurrently to `_vasco.search` and the SERP appends as the next turn; on `finish` (or budget exhausted) the final `FilterDecisions` is produced over the same warm conversation. Action turns run without thinking (cheap); the final verdict uses the configured reasoning. Bounded by `max_steps`/`max_searches`/`max_results`. **Fail-open**: vascod `None` → "no results"; LLM `None` → returns `None` so the caller fails open. The `messages` path keeps the `[criteria+items]` prefix cached across turns (observable via `cache_hit_tokens`/`cache_miss_tokens` in the trace). `curate_items` picks this over `curate_entries` when corroborate is enabled; the shared judging prompt comes from `_build_curate_instructions`, the verdict decode from `_parse_decisions`.
- `FilterDecisions(items: list[FilterItem], coverage: list[CoverageItem])` Pydantic schema for structured output. Step 3 emits one `CoverageItem` per passing topic: `continues` (existing ledger topic id, or null = new), `label` (stable canonical topic name), `section`, `state` (latest factual state — the ledger memory, and the digest paragraph for new topics), `update` (one-sentence delta, set only when `continues` is set — the digest paragraph for continuing topics), `citations`. The digest render (`tasks/feeds.py`) shows `update or state`; the ledger merge always stores the full `state`.
- Filter criteria come from `curate_cfg["criteria"]`; the coverage ledger (passed as `ledger=`, already narrowed by `recall.select_ledger`) is rendered by `_format_ledger` (`recall.render_topic`: id, freq, since, last, label, state, then any dated instalments with their sources) and drives Step 2 dedup + the explicit-`freq` escalating-trajectory bar (tiered: freq 1–2 concrete update, freq 3+ picture-changing development, freq 8+ reversal/resolution/rupture only) plus a daily cap (the prompt states today's date; a topic whose `last` is today is held to the freq 8+ bar — at most one routine instalment per topic per day). The aged `rollups` (passed as `rollups=`) render via `_format_rollups` into a `## Background` section — significance/resurfacing context only, never deduped against.
- `curate_entries` returns `(results_dict, coverage) | None`:
  - `results_dict` maps `str(id) → {"pass": bool, "reason": str}` (the Pydantic `FilterItem.passes` field serializes as JSON `"pass"` for LLM-friendliness).
  - `coverage` is `list[CoverageUpdate]` (the `pipeline.py` NamedTuple), converted from `CoverageItem` at the return boundary.
- `CoverageItem` is the Pydantic structured-output model; `CoverageUpdate` (NamedTuple from `pipeline.py`) is the pipeline type, used for the ledger merge (`feed_state.apply_coverage`) and to derive `MemoryParagraph`s for the digest render in `tasks/feeds.py`.
- When `explain: true`, passing-item reasons are ELI5-style (2–3 sentences); `analysis` forces it.
- Item descriptions in the payload are cut to `CURATE_DESCRIPTION_MAX` (512) characters: pull keeps bodies whole for the targets, but the classifier only needs the gist.
- Feed-level bypass: feeds with `curate.skip: true` are tagged in `tasks/feeds.py` via `item.meta["curate_skip"]` and skipped from the LLM payload (they always pass).

- Other tasks' matching topics (passed as `related=`, `(task, topic)` pairs from `recall.select_related`) render via `_format_related` into a `## Related coverage from other feeds` section, each tagged `task=`: background on what is known, never deduped against or continued.

## `recall.py` — which ledger topics a curate call sees

The ledger keeps up to 200 topics per task; a prompt gets a selection within a fixed budget, plain text matched against plain text (no entities, no embeddings: converting between kinds of data adds noise).

- `select_ledger(ledger, items)` — within `LEDGER_PROMPT_CHARS` (22k, what the old whole 60-topic ledger cost): topics touched in the last `RECENT_DAYS` (3) always (dedup and the daily cap need them), then the topics matching this batch, then the rest by recency. Only matching topics with 2+ instalments keep their `log` (where the model weighs whether an item advances a story; one instalment repeats the state); the rest are compact, which keeps the ledger broad, since an item in another language than the label doesn't match and dedup then rests on the topic being shown.
- `select_related(others, items)` — other tasks' topics that match an item, within `RELATED_PROMPT_CHARS` (4k).
- `_matches` — a match shares 2+ words with the topic's text (label, state, log), 2 of them from its label (the stable name); scored by IDF computed over the topics and the items together, so what every news item says (weekdays, years, "model") weighs little. An item is matched on its title and the first 300 chars of its description. Up to 3 topics per item. Tuned on real state: looser rules (any 2 shared words, BM25 over long summaries) matched mostly filler across tasks.
- `render_topic(entry, task=)` — the prompt text of one topic, history cut to the last 3 instalments of 160 chars.

## `releases.py` — releases task LLM steps

- `triage(groups, handle, criteria=, contexts=)` — one `complete_structured` call (`Triage`: per repo the urgent `line_ids` and a summary) over this run's new lines, numbered across repos, each repo's `context` (how the reader uses it) under its heading: a line is urgent only if it touches that use. `DEFAULT_URGENT` criteria unless `releases.urgent` is a string. Ids not offered for that repo are dropped, and ids echoed into a summary as `(6)` are removed (`_strip_ids`: they meant nothing to the reader); a failed call flags nothing (fail toward the digest).
- `summarize_digest(project, lines, handle, context=, instructions=)` — one `complete_structured` per repo (`length.BudgetedText`, budget `length.RELEASE_DIGEST`; `additions` to the eval log): a Markdown summary of its pending lines, breaking changes first, no PR numbers (the full changelog is the message's detail). `None` on failure (the task then lists the raw lines).
- Both write for a user of the project, not a contributor (`_PLAIN`, from inbox feedback that the summaries read worse than the changelog): a first TL;DR line on what it means for the reader and whether to act, plain words, internal names explained or left out, and with a `context`, what doesn't touch that use left out.
- Both record to the collector as `summarize` calls (item id `<task>:triage` / `<task>:<project>`); both use the global summarize model.

## `length.py` — length budgets for LLM-written text

A single length cap reads as a target, so every text swells toward it. Instead a `Budget(floor, ceiling)` in characters: `directive(budget, field)` tells the model to aim for the floor and go past it, up to the ceiling, only for sentences that each add something the reader would otherwise miss, listing each such sentence in `additions` (`Addition(sentence, adds)`) with what it adds. `additions` never reaches the reader; it is kept in the eval log (`additions_record`, None when the text stayed within its floor) so the extra length can be judged. Budgets: `SUMMARY` (600/1600, feed summaries), `RELEASE_URGENT` (300/800, the triage's `UrgentRepo.summary`, whose `additions` ride in the triage's logged JSON), `RELEASE_DIGEST` (500/1500). `BudgetedText` (`text` + `additions`) is the structured answer for a call that writes one text.

Text nobody wrote to a budget is cut with `lead(text, limit=SUMMARY.ceiling)`: at the last paragraph, sentence or word break in its second half, ending in "…". `tasks/feeds.select_items` applies it to a feed entry's own description when it is shown without a summary; curation still reads the whole description.

## `filter_heuristic.py` — regex-based filters

Pure functions used by `pull/feed.py` during feed parsing:

- `apply_regex(cfg, text)` runs a flat `_TextTransform` op-set on a single field: `remove` (raw regex or list, `re.sub`'d out), `extract` (keep the match), `replace`/`with`. Consumed for the `description`/`title` blocks. Dropping a whole field (`ignore.description`) is handled in `pull/feed.py`, not here.
- `url_filtered(url, needles)` checks whether the URL contains any of `skip.url_contains`.

## `_vasco.py` — thin client to the vascod daemon for URL content extraction

paperboy **no longer imports vasco as a library** — it is a thin client of `vascod`, the resident vasco daemon (`vasco serve`), reached over a UNIX socket (`$XDG_RUNTIME_DIR/vasco/vascod.sock`, overridable via `VASCO_SERVICE_SOCKET`). This module vendors a ~40-line stdlib socket client (length-prefixed JSON, mirroring `vasco/service/protocol.py`); `PROTOCOL_VERSION` is vendored and a mismatch is logged. The public function signatures are unchanged — only the transport moved.

- `configure()` — **no-op** retained for call-site compatibility (Config + Cache now live in vascod, not in paperboy's process).
- `fetch_content(url, refresh=False, languages=None)` → `(markdown, og_image) | None` — sends `{op:"fetch"}`; used by `summarize_items` during batch summarization. `languages` (preferred YouTube transcript languages, most preferred first) is sent only when set; vascod then picks original language if listed > first listed language with a track > original, and skips its cache for that fetch. Unset → vascod's `adapters.youtube.languages` default.
- `fetch_content_with_title(url, refresh=False, languages=None)` → `(markdown, title, og_image, is_youtube) | None` — used by CLI `--summarize`, `--get-content`, and benchmark.
- `fetch_raw_html(url, mode="auto")` → `str | None` — sends `raw=True`; returns the original HTML.
- `fetch_listings(url, refresh=False)` → full envelope `| None` — real-estate listings (gated on `mode_used == "realestate"`); listings in `env["quality"]["listings"]`.

The daemon runs the same `mode="auto"` pipeline (HTTP-first, escalating to the shared Camoufox browser server on bot-blocked pages) over the one shared SQLite cache (`~/.cache/vasco/cache.db`), and adds cross-consumer single-flight + per-domain rate-limiting. CLI one-shots use `refresh=True`. **Requires vascod running** (`systemctl --user status vascod.service`); if it's unreachable, every fetch returns `None` (logged) and paperboy skips that item this run. Concurrency stays paperboy-side: `process/summarize.py`/`pull/realestate.py` `asyncio.gather` over many `fetch_content`/`fetch_listings` calls, which become N coordinated `fetch` messages to vascod (paperboy does not use a batch `fetch_many`).

## `summarize.py` — LLM summarization

- `summarize_items(items, cfg_by_id, handle, ...)` — the batch stage over `Item`s: fetches article content concurrently via `_vasco.fetch_content` (falling back to the feed body), calls `summarize_entry` per item, dedups by URL, fills `Item.image` from the article's og:image when the item had none, and records each call to the collector (model, tokens, latency and the sentences past the floor stay there, not on the message). `cfg_by_id` maps item id → (language, instructions); `languages_by_id` maps item id → preferred transcript languages for the vascod fetch. The summary language is independent: `language` unset still mirrors whatever transcript language was fetched.
- `summarize_entry(title, body, adapter, ...)` summarizes a feed entry. One `complete_structured` call returning `length.BudgetedText` under the `length.SUMMARY` budget; the reader gets `text`, the eval log its `additions`.
- `summarize_transcript(title, transcript, adapter, ...)` summarizes a YouTube transcript.
- `run_summarize(url, adapter, model, language)` — CLI `--summarize` entry point. Fetches via `_vasco`, routes YouTube vs article, prints summary.
- `run_get_content(url)` — CLI `--get-content` entry point. Fetches via `_vasco`, prints extracted text.
