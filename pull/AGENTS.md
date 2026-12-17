# pull/

Source implementations. Each implements `pipeline.Source` and returns `PullResult` (or `None` on failure — caller must not update state).

## `feed.py` — RSS/Atom feeds

`RSSSource(Source)` wraps `get_new_entries(feed_cfg, seen, session)`, returning `(feed_title, current_items, new_entries: list[Item])` or `None` on parse failure.

A `youtube` pull item is **not** a separate source — `config.get_feeds` expands it into a `feed` dict (URL built from `channel_id`), so it flows through `RSSSource` unchanged. See `config/CLAUDE.md`.

`_parse` picks the reader by what was fetched, so every kind below yields feedparser-shaped entries (`link`, `title`, `published_parsed`, `summary`) and the rest of `get_new_entries` is shared:

- **Hacker News** (`hackernews.py`, URL under `hn.algolia.com/api/v1/search_by_date`, from the `hackernews` sugar): the Algolia HN Search API's newest stories with at least `points` votes, so a story shows up once it crosses the bar. A link post links its article; a post without one links its discussion and carries its own text as the body, flagged `body_is_content` (summarize reads it instead of fetching). Each entry's discussion is `comments`, which becomes the item's first `meta["links"]` entry ("Comments") unless it is the item's own URL — RSS `<comments>` gets the same. Fetched with the session's own agent, not the browser one.
- **Sitemap** (`sitemap.py`, a `<urlset>` body): a Google News sitemap gives each URL its `news:title` and `news:publication_date`; a plain one only `lastmod`, so the entry is titled from its slug and flagged `title_from_page` (summarize swaps in the page's title). URLs without a date are dropped — nothing would tell a new page from the archive. A `<sitemapindex>` is a failed pull (point the feed at a child sitemap).
- **RSS/Atom** via feedparser, otherwise.

A feed's `match` regex keeps only entries whose URL matches; the rest never reach state. It is what makes a whole-site sitemap usable (`/the-batch/issue-`). The flags `body_is_content` / `title_from_page` carry onto `Item.meta`.

- `feed_title` resolves `cfg.name → parsed.feed.title → url` and propagates through `PullResult.name` onto the feed dict in state.
- A recognized feed with no entries is a successful pull, not a parse failure. feedparser flags `NonXMLContentType` on every feed here because it gets bytes with no Content-Type header, so that flag alone doesn't count as an error. HTML and truncated bodies still return `None`.
- `current_items` dicts include `source_date` (ISO8601) when the entry has a pubDate/updated date.
- Entry ID is `entry.link`; entries with no link, not matching the feed's `match`, or older than 7 days are skipped.
- Bodies are HTML-stripped (BeautifulSoup `get_text`) and Markdown-escaped, never truncated: each target cuts to its own limits (Discord in `push/discord.py`, the inbox in `push/inbox.py`), and the curate prompt to `CURATE_DESCRIPTION_MAX`.
- `_entry_image` resolves a single image URL from feed metadata only, via fallback chain: `media_thumbnail` → `media_content` (medium `image` or `image/*` type) → `enclosures` (`image/*`) → `links` (`rel=enclosure`, `image/*`). It does not scrape `<img>` tags out of body HTML.
- `get_new_entries` reads the **already-resolved** `ignore` / `skip` / `description` / `title` blocks off the feed cfg — `tasks/feeds.py:pull_feeds` merges the global→task→feed (+ youtube-scope) layers and injects them. The blocks:
  - `ignore.description` → drop the body entirely (`body = ""`); else `description` runs `apply_regex` (`remove`/`extract`/`replace`); `title` likewise. Their `links` op (`{label: regex}`, `regex_links`) is read off the untransformed text first and becomes the item's `meta["links"]` (`{url, label}`; the inbox lists them after the item's URL, Discord ignores them) — e.g. lifting HN's "Comments URL" into a link before `remove` drops the line. `ignore.image` is consumed later (`tasks/feeds.py` meta loop), not here.
  - `skip.url_contains` → `url_filtered`; `skip.shorts` → `/shorts/` URL check; `skip.livestreams` → livestream check.
- `skip.shorts` drops unseen entries whose link contains `/shorts/` (YouTube surfaces Shorts as `/shorts/<id>` links; regular videos are `/watch?v=`). Cheap URL check, no fetch — self-gates to YouTube.
- `skip.livestreams` drops livestreams (live, upcoming, or VODs of past streams). The feed carries no live flag, so `_is_livestream` fetches each new `/watch` page directly via the shared aiohttp session (browser UA) and checks `"isLiveContent":true` — vascod can't serve this since it routes YouTube URLs to its transcript adapter. Runs **last and only on survivors** of the url/shorts filters (`_live_url_set`, concurrent — non-`/watch` URLs are skipped, so it self-gates to YouTube), since it costs one fetch per entry. **Fail-open**: a fetch error or non-200 keeps the entry. One fetch per video ever (the entry is then marked seen).
- Dropped entries (url/shorts/livestreams) stay in `current_items` so they're marked seen and not reconsidered.

**Gotcha:** `get_new_entries` reverses feedparser's order (oldest-first). So when the LLM curate filter sees XML items, the first XML item is `id=N-1`, the last is `id=0`. Tests need to wire `queue_filter` responses accordingly.

## `research.py` — agentic research over vasco

`run_research_task(task_cfg, instructions, model, *, adapter, reasoning, trace)` runs a bounded agentic loop: each turn the LLM emits a `ResearchAction` (`search` / `read` / `finish`) via `complete_structured`; paperboy executes it against vascod (`_vasco.search` for a real DDG/Tavily SERP, `_vasco.extract` for query-ranked page passages), accumulates sources in `ResearchState`, then synthesizes a final cited answer via `complete`. Bounded by `max_steps` / `max_searches` / `max_reads` (termination guarantees, not cost tracking). Never raises — a vascod `None` is treated as "no results", an LLM `None` ends the loop early and we synthesize from what was gathered. Replaces the old provider-`web_search` search source; retrieval now comes from vasco (cache, escalation, quality scoring). `tasks/research.py:process_research_task` wraps it into the pull→push flow, with the answer's three most cited sources (`cited_links`, counting `[[n](url)]` links, labelled by host) as the item's `meta["links"]`.

## `release.py` — GitHub releases

`fetch_releases(repo, session)` reads `api.github.com/repos/<repo>/releases` (30 latest, drafts dropped, oldest first; anonymous unless `GITHUB_TOKEN` is set; `None` on any failure). Each `Release` carries its notes as `changelog_lines(body)`: `(key, text)` per line, with headings, `New Contributors`/assets sections, the `Full Changelog` footer, admonition markers (`> [!WARNING]`), images and HTML comments left out, pull-request URLs shortened to `#n`, ` by @user` dropped. The key is `pr:<n>` when the line names a pull request, else its normalized text: cumulative notes (each prerelease repeating everything since the last stable) then repeat keys, and `tasks/releases.py` reports each key once. `selected(cfg, releases)` applies the repo's `prereleases` (default off) and `match` regex on the tag.

## `realestate.py` — structured real-estate listings via vasco

- `pull_realestate(realestate_cfgs, seen_per_url)` fetches each configured `url` concurrently via vasco's `realestate` adapter (`fetch_listings` in `process/_vasco.py`), which returns an envelope with normalized listing dicts in `quality.listings`. Returns `dict[url, PullResult | None]`; `None` means that source failed (missing url, fetch error, or vasco didn't route it to the realestate adapter) — caller must preserve its prior state.
- All parsing lives in vasco now: it picks the parser by domain (currently vivareal only), handles transport (HTTP-first, browser escalation, SQLite cache, per-domain strategy), and emits normalized fields (`price`, `area`, `bedrooms`, `images`, …). paperboy only maps listings → `Item` (`_to_item`) and applies policy. `_to_item` absolutizes relative image URLs via `_abs_url` (`urljoin(listing["url"], img)`) — a portal may emit `../imoveis/x.jpeg`, which Discord rejects as a non-absolute embed image URL (HTTP 400). Ideally vasco's parser would emit absolute URLs; this is paperboy's boundary-layer backstop.
- Policy helpers: `_passes_area_per_room` (drops cramped layouts when `min_area_per_room` is set; unknown area/bedrooms pass through), `_passes_neighborhood` (block-list when `exclude_neighborhoods` is set; drops listings matching an excluded entry via case/accent-insensitive substring match (`_normalize`); listings with no `neighborhood` field pass through), `_format_body`/`_title` (Discord rendering), `_fields` (price, fees, area, rooms, neighborhood as `meta["fields"]`, shown by the inbox; the neighborhood also as `meta["tags"]`, group `neighborhood`), `max_items` cap on new items per run.

## `weather/` — Open-Meteo forecast

`WeatherSource(Source)` (`weather/__init__.py`, with `build_url`) fetches forecast JSON (no auth), formats text into `Item.body`, returns a single `Item`. The URL passes `past_days=7` so each response includes the last 7 days of actuals — the smart-mode practical baseline rides on the same HTTP call as the forecast.

Package layout: `common.py` (shared helpers + `get_json`), `verbose.py` (default formatter), `smart.py` (signal-only formatter + anomaly machinery + its thresholds), `climate.py` (Archive-API normals).

Two formatter branches by `cfg["kind"]`:

- **Verbose (default)** — `verbose.format_message` → `_format_today` (header + daily summary + hourly rows at 5/7/9…23h) + `_format_forecast` (one compact line per upcoming day).
- **Smart (`kind: smart`)** — `smart.format_smart_message` → `_format_smart_today` (header + apparent min/max + conditional UV / rain / hot (`🥵 quente`) / cold (`🥶 frio`) interval lines + golden-hour line) + `_format_smart_forecast`. The four interval signals all run through one primitive, `common.threshold_windows` (full-24h scan, **all** contiguous blocks ≥ `min_hours`, each with its peak), rendered via `_join_windows` (`10h–16h, 19h–21h`). Hot/cold/UV use `min_hours=MIN_WINDOW_HOURS` (2); **rain uses `min_hours=1`** — a lone high-probability hour is worth flagging. UV uses the block peak for `(pico N)`; rain's daily prob/mm gate still decides whether the line appears at all, then the hourly blocks fill the window. Each upcoming forecast day fires only if rain crosses thresholds OR an apparent-temp / humidity anomaly fires. `format_smart_report` returns the text plus whether any σ-anomaly fired (`format_smart_message` is the text alone); `WeatherSource` then sets `meta = {"level": {"name": "unusual", "tone": "warning", "icon": "cloud-exclamation-point"}, "priority": 3}` so an unusual day ahead reaches the inbox as a heads-up instead of the routine quiet report.

### Anomaly detection

- `_evaluate_anomaly(value, hist, recent)` checks two frames with OR semantics: hist (climate normals — `SIGMA_HIST` σ) and recent (past 7 days — `SIGMA_RECENT` σ).
- The stronger frame renders via `_render_anomaly_suffix` as e.g. `(+5° vs normal 28°)` or `(+3° vs semana 30°)`.
- σ-multipliers drive the decision but are intentionally omitted from the rendered line to keep it scannable.
- If both baselines are unavailable, the anomaly section is silently skipped (rain may still emit).

### Baseline helpers

- `_baseline_from_normals(normals)` extracts `(μ, σ)` per metric from the cache.
- `_recent_baseline(daily, hourly, day_idx)` computes `(μ, σ)` over the 7 daily indices before today using `statistics.fmean` / `statistics.stdev`.
- Both return `dict[metric, (μ, σ) | None]` — `None` when fewer than `RECENT_MIN_SAMPLES` valid values or required cache keys are missing.

### Climate fetch

- `climate.fetch_climate_normals(cfg, session)` hits the Open-Meteo Archive (5-year ERA5 window for the current calendar month), stores both μ and σ for each metric.
- `climate.climate_cache_fresh(cache, now_local)` requires `cache["month"]` to match the current local month **and** `apparent_max_std` to be present — old σ-less caches are silently treated as stale.

### Shared helpers (`common.py`)

`threshold_windows` (the unified smart-mode interval scanner: all 24h blocks ≥ `min_hours`, each as `(start, end, peak)`), `uv_window` / `_hourly_window` (single-block, every-2h `_DISPLAY_HOURS` scan — kept for the **verbose** formatter only), `daily_humidity_mean`, `wmo_emoji`, `uv_label`, `weekday_pt`, `header_line`, `day_value`, `find_today_idx`, `find_hourly_index`, `get_json`. Smart-only: `_pick_apparent_anomaly` (renders the apparent_max or apparent_min with the largest combined σ-magnitude — `_decision_magnitude`).

### Threshold constants (`smart.py`)

Module-level, not config-exposed: `RAIN_TODAY_PROB_MIN`, `RAIN_TODAY_MM_MIN`, `RAIN_NEXT_PROB_MIN`, `RAIN_NEXT_MM_MIN`, `SIGMA_HIST` (3.0), `SIGMA_RECENT` (2.0), `SIGMA_FLOOR` (0.1, avoids divide-by-near-zero), `RECENT_MIN_SAMPLES` (4), `COMFORT_TEMP_MIN`/`COMFORT_TEMP_MAX` (hot/cold cutoffs), `MIN_WINDOW_HOURS` (2 — shared min-duration for every interval line), golden-hour knobs; `CLIMATE_NORMAL_YEARS` (5) lives in `climate.py`.

### State cache

`tasks/weather.py:process_weather_task` reads `state["tasks"][name]["climate"]` and passes it via `cfg["_climate_normals"]`. Stale cache triggers a fresh fetch that's included in the returned task state slice. Uses `zoneinfo.ZoneInfo` (stdlib); no new dependencies.

## `finance.py` — yfinance quotes

`FinanceSource(Source)`. yfinance is sync — calls run via `asyncio.to_thread`. Cfg sub-key picks the mode:

- **`report`** — `_fetch_quote_with_history` (1y daily history → last close, 5-trading-days-ago close, 52w `High.max` / `Low.min`) per ticker. Titled `📊 <date>`; the body is one `### TICKER` H3 per ticker followed by a `**now**: price | **week**: ±N.N% | **52w**: low (−X%) – high (+Y%)` line. Prices carry their own currency (`Quote.unit`, from `_unit`: yfinance's history metadata, which the fetch already holds — `$`, `R$ `, `€`…, another currency's code, nothing for an index such as `DX-Y.NYB`).
- **`macro`** — `_pull_macro(regions, session, keys, task_name)`: one item per region, titled `🏦 <country> · <date>` (id `<region>:<date>`, so a same-day rerun replaces it in the inbox), built by `pull/macro.py`'s `REGIONS[region](session, today, keys)`. `br` (`pull_br`) fetches three open APIs concurrently over the shared aiohttp session: the Selic target and its change at the last COPOM meeting (`www.bcb.gov.br/api/servico/sitebcb/historicotaxasjuros`), the 12-month IPCA (IBGE SIDRA, table 1737 variable 2265), and the Focus survey's annual medians for IPCA, Selic, USD/BRL and GDP this year and next (Olinda `ExpectativasMercadoAnuais`, `baseCalculo eq 0`, the last 21 days), each with its change since the survey a week before, shown only when it moved. Olinda refuses a `$filter` with `+` for spaces, hence `_odata`'s own encoding. A failed source drops its lines; all three failing drops the region (logged); no region left → `None`, so the task retries next run. BCB's SGS series API (`api.bcb.gov.br`) is not used: it was down when this was written. `us` (`pull_us`) reads ten FRED series concurrently (`api.stlouisfed.org/fred/series/observations`; the key comes from the global `fred.api_key` or `$FRED_API_KEY`, which `tasks/finance.py` passes in as `cfg["_keys"]`; without one the region is skipped and logged): the target range (`DFEDTARL`/`DFEDTARU`, the last move found by scanning back through 400 days of the upper bound), 12-month CPI and core PCE (`CPIAUCSL`/`PCEPILFE` with `units=pc1`, FRED's change from a year earlier), the FOMC's projection medians for this year and next (`FEDTARMD`, `PCECTPIMD`, `GDPC1MD`, `UNRATEMD`, dated by year), and the 5-year breakeven and 10-year yield (`T5YIE`, `DGS10`) with their change over the week. The key travels in the URL, so `_get_json(secret=)` redacts it from a logged error (ERROR lines reach the ops inbox).
- **`monitor`** — `_fetch_quote_fast` (fast_info: last_price, and `open` as `Quote.day_open`). Each rule sets any of `delta` (move since `state["tasks"][name]["tickers"][<t>]["last_price"]`, the previous tick), `day_delta` (move since the session's open, labelled `today`; alerts when the move reaches a new whole multiple of `day_delta` or turns past the open, tracked as `day_steps` against `day_open` in state, so a move that holds alerts once) and `price` (`band_side` for crossing alerts). Returns zero or one batched `Item` rendered by `_format_monitor` in the same H3 shape as report, titled by `_monitor_title` (e.g. `AAPL ↓ 5.4% · NVDA $950.00 (band high)`), with `meta["priority"] = 5` when a ticker left its price band, and `meta["level"]` from `_monitor_level`: `out of band` (warning tone) when one left its band, `back in band` when the alerts are only returns into one, else `move`, its icon `trending-up`, `trending-down` or `arrow-up-down` by which way the prices went (`Alert.rising`). Neither mode fills `meta["fields"]` (the body already carries every price); both set `meta["heading"]` so Discord's text target puts the title on top. Both tag the message with their tickers (`meta["tags"]`, group `ticker`). Delta + level firing together collapse into one section joined by `|`. State threads bidirectionally through cfg: `_state_tickers` (input), `_new_state_tickers` (output mutated onto cfg, read by `tasks/finance.py:process_finance_task`).

### Market-hours gating

Every monitor rule passes through `_is_market_open(exchange, now_utc)` before the yfinance fetch.

- `_infer_exchange(ticker)` classifies by suffix: `.SA` → b3, `=X`/`.NYB` → fx, `X-USD` → crypto, else us_equity.
- Per-rule `exchange:` overrides inference.
- Schedules (`_SCHEDULES`) are wall-clock times in IANA timezones — `zoneinfo` handles DST automatically.
- FX uses Sun 17:00 ET → Fri 17:00 ET cycle. Crypto is always open.
- Closed-market tickers are skipped (no fetch, no alerts) but prior state preserved as next open-tick baseline.
- Holidays not modeled — half-day or holiday closures fetch and see no movement, which is acceptable.
- `_now_utc()` is a module-level indirection so tests can monkeypatch the wall clock.

User writes yfinance symbols verbatim (e.g. `DX-Y.NYB`, `USDBRL=X`) — no alias map. `_fetch_quote_with_history` and `_fetch_quote_fast` are module-level so tests monkeypatch them.
