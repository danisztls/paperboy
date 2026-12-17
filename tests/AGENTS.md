# tests/

Pipeline + helper test suite (~360 tests, ~2s). Run with `uv run pytest`.

## Cost

Every test justifies itself and its cost: its reason (the bug it guards, the contract it pins) against its time. A test that is slow and adds little (a duplicate of another, a change-detector on a tuned constant or exact string, a shape the type checker already gives) is cut down or deleted, not kept for coverage. Fast basic tests run in a few ms; a test past ~50 ms needs a reason. Sweep a handful of cases, not hundreds.

What each test costs is recorded by `tests/ledger.py`, a pytest plugin loaded on every run (`addopts` in `pyproject.toml`): `test-times.json` (per test: last `ms` including fixtures, `mean`, `runs`, `at`) and `test-runs.jsonl` (one line per run: count, failures, wall time, ten slowest), both gitignored at the main checkout's root. The slowest by mean: `jq -r 'to_entries | sort_by(-.value.mean)[:15][] | "\(.value.mean)ms \(.key)"' test-times.json`.

Slowness from production waits is a harness gap, not the test's cost: pacing sleeps are module constants (`push.inbox.PACE_SECONDS`, `push.discord.PACE_SECONDS` / `CHUNK_PACE_SECONDS`) zeroed by the autouse `_no_pacing` fixture. A new wait goes the same way.

## Approach

Tests call `process_feed_task` / `process_research_task` / `process_weather_task` / `process_finance_task` directly (not the `_async_main` orchestrator, not the CLI), passing a `RunContext` built by `conftest.make_ctx(session, ...)`. Two boundaries are faked; everything else is real.

- **`FakeLLMAdapter`** (`conftest.py`) — `LLMAdapter` subclass with two queues: `queue()` / `queue_text()` for `complete()` calls and `queue_structured()` / `queue_filter()` for `complete_structured()` calls. Wrapped into `ModelHandle`s by `make_ctx(session, curate=..., summarize=..., research=...)` — no monkeypatching needed. Exhausted queues raise loudly so missing canned responses fail the test rather than hanging. The research loop additionally fakes `process._vasco.search`/`extract` (see `test_research.py`'s `FakeVasco`/`patch_vasco`).
- **`aioresponses`** — intercepts at the `aiohttp` transport layer. Real `RSSSource`, real `Discord*Target` (including `_post_webhook` retry-on-429), real `File*Target` all run; only the network is mocked. Content extraction runs through vasco (httpx-based, not intercepted by aioresponses).

Fixtures live in `tests/fixtures/` (`feed_basic.xml`, `feed_b.xml`, `article_basic.html`). Helpers `make_curate_cfg` / `make_research_cfg` build task config dicts inline.

## Scenarios covered

- Curate happy path, already-seen dedup, single-feed pull failure (`None` from `Source.pull()` must not update `last_run`), filter-fails-twice fail-open.
- Digest with `cite_map` resolution (structured `MemoryParagraph.citations` IDs → `[Source](url)` in `FileDigestTarget` and `[[Source](<url>)]` in `DiscordDigestTarget`; the stored `coverage.ledger` topic states are plain text, no markers to strip).
- Push dispatch (`test_delivery.py`): an inbox-only task, a primary inbox refusing an item (retried; Discord and file secondaries only get the delivered one), a failing secondary inbox not holding back state, and a refused primary inbox digest saving no state. A refused text report saves no state unless `retry=False` (research). A feed's `inbox` block overriding the task's priority/level/tags. Inbox targets themselves (`test_push_inbox.py`): envelopes (key, level, per-item priority/level/fields, tags and their config check), field limits, global-block and env fallback, a digest as one message per topic (label title, inherited section tag, date:topic key, a refused topic raising after the rest), feedback offered on every message and logged with the body and details shown, details (the curate reason as "Why", then `meta["details"]`, four at most, sharing 32 KB; a topic's own), item links, research `cited_links`, images (cap, alt, `skip_image`) and the resend without images past the image allowance. Smart weather flagging an anomalous day ahead (`test_pipeline_weather.py`). A finance monitor's `day_delta` (once per step from the open, holding and easing back silent, a turn and a new session alerting afresh; a rule needing something to watch), its inbox message (title, band-exit priority and level, no `meta`, ticker tags), its level by what fired and which way (`_monitor_level`), report prices in their own currency (`R$`, none for an index), the `macro: [br]` report (COPOM, SIDRA and Olinda mocked: rate change, week-over-week Focus deltas, a failed source dropping only its lines, region validation; `us` over a mocked FRED: the global key, `pc1` units, the last move of the target, a missing key posting nothing, the key never logged) and a refused monitor post keeping the old baseline (`test_pipeline_finance.py`). The ops error report (`test_push_ops.py`): one error message per run, nothing without errors or a channel, the 50-line cap, each error in full with what was logged before it and the run log as details, an unreachable inbox only warning. Inbox and Discord pacing are zeroed by an autouse conftest fixture.
- Feedback collection (`test_feedback.py`): answers appended and joined with the sent log, the cursor from `cursor.json` (else the answers) and `more` paging, other publishers' answers skipped, a later answer replacing the earlier one to the same message, a deleted answer not collected again, a failed read skipped, no inbox no request, old sent entries dropped.
- Releases (`test_releases.py`, GitHub API mocked): changelog lines keyed by PR with credits and admonitions dropped, a repo's first look recording without posting, new lines waiting for the digest (only unseen lines, triage prompt), an urgent line posting at once and leaving `pending` (unknown ids ignored), the repo's `context` in the triage prompt and line ids echoed into its summary removed, a failed urgent post saving nothing, the digest posting and clearing `pending`, the repo's `context` in the digest instructions, one inbox message per repo (title, repo tags, repo instructions; a refused repo staying pending alone and holding the clock), its "Changelog" detail, an urgent inbox message's flagged lines as its only detail, raw lines when its summary fails, prereleases off by default, GitHub down saving nothing, and the config checks.
- Coverage merge (`test_coverage_ledger.py`): new-topic seeding (freq 1), continuation (freq++, state refresh, `first_seen` preserved), slug-collision merge, dormant eviction folding into a month rollup bucket (freq preserved), and rollups carrying forward across runs; digest paragraphs carry the topic id `apply_coverage` gives them, a "Ledger" detail with what the ledger knew of the topic, and a "Why" from the reasons of the items it cites.
- Research task happy path + loop limits (`max_steps`/`max_reads`), query/URL dedup, vascod-failure and decision-`None` resilience.
- Agentic corroboration curate (`curate.corroborate`): the search → finish → verdict loop over a warm conversation, with `process._vasco.search` faked; verdicts decode onto items and the final call carries a multi-turn `messages` conversation.
- `--analysis` filter render (`test_render.py`): the corroboration trajectory (searched queries + top hits) and cache hit ratio show on the agentic path, and are omitted on the standard path.
- `config.scope.layer_dict` (global→task→feed block merging: precedence, partial overrides, non-dict/None blocks skipped, inputs not mutated).
- Config `include:` (`test_config_include.py`): globbed and listed task files appended in order with `!secret` resolved, a missing path or non-list file rejected, duplicate task names across files, validation errors naming the task.
- Config template (`test_config_template.py`): `config/config.yaml.template`, copied under its own name with stand-in values for its `!secret` keys, loads as YAML and validates clean, so the template can't drift from the schema.
- Length budgets (`test_summarize_length.py`): the summarize prompt sets the `length.SUMMARY` floor and ceiling, with the task's own instructions after it; the reader gets the text alone, and the sentences past the floor (`additions`) land in the trace and, for a release digest, in the eval record. A summarized item carries no detail on how it was made (those stay in the capture). Summaries and release digests are structured calls, so tests queue them with `queue_structured(BudgetedText(...))`.
- Leads (`test_length_lead.py`): a long description is cut at a paragraph, then a sentence, then a word break past half the limit, never longer than the limit.
- `main.merge_task_results` orchestrator invariant — empty / exception task results leave state untouched.
- `main.prune_old_files` retention sweep.
- `claude_cli` adapter (`test_claude_cli_adapter.py`): the subprocess boundary is faked (`shutil.which` stubbed + `asyncio.create_subprocess_exec` → `_FakeProc`), asserting argv construction (hermetic flags, `--system-prompt`/`--effort` conditionals, no `--json-schema`), the `messages`→system+body render, structured parse + trace keys, env auth-stripping, prompt-over-stdin, and fail-open paths. No real `claude` call.

- `anthropic` adapter (`test_anthropic_adapter.py`): the HTTP transport is faked beneath the real SDK (`httpx2.MockTransport` returning an SSE stream), asserting the JSON body sent (reasoning→thinking/effort mapping, `messages`→system fold + `cache_control`, native `output_config.format` schemas for the real response models, the `fallbacks` opt-in per model) and the fail-open paths (refusal, invalid or constraint-violating JSON, HTTP errors). No real API call.

## Not covered

- Real-estate task (vasco realestate adapter).
- `asyncio.gather(..., return_exceptions=True)` isolation at the `_async_main` level.

Production-class `monkeypatch` is confined to two spots: `asyncio.sleep` in the fail-open test (to skip the 10s curate retry delay — stdlib), and the `claude_cli` adapter test (which stubs `shutil.which` + `asyncio.create_subprocess_exec` to fake the `claude` subprocess). The rest of the suite fakes only the LLM-adapter and aiohttp boundaries.

## Gotcha

`get_new_entries` reverses feedparser's order (oldest-first), so the LLM curate filter sees XML items in reverse: the first item in the XML is `id=N-1`, the last is `id=0`. Keep this in mind when wiring `queue_filter` responses.
