# TODO

## Inbox pilot: move notifications from Discord to the inbox

Discord stays a supported target; only the live config moves to the inbox. The inbox is a pilot, so iterate in small steps.

Done: one push step for every task kind with a primary target (`tasks/delivery.py`), inbox pacing, replace-on-repost `key`, per-task `level`/`priority`, curate reason as `meta.why`, global `inbox` block, run errors to `inbox.ops_channel` (`push/ops.py`).

### Before the cutover

- [x] Get the inbox URL; add the token to `secrets.yaml` as `inbox_token`.
- [x] Make sure the token may create channels, or create them in the inbox first (an unknown channel answers 404).
- [x] Settle the channel mapping. In use, by purpose rather than by task kind (most tasks are feeds):
  - `alerts`: urgent feeds, priority 4, `warning`
  - `tech`: technology feeds
  - `videos`: YouTube channel tasks, priority 2 (silent)
  - `digests`: digest tasks, priority 2
  - `news`: general and local news
  - `finance`: reports and finance news at priority 2, the intraday monitor at priority 4, `warning`
  - `weather`: priority 2
  - `ops`: paperboy's own errors

### Cutover

1. [x] Inbox as a copy: add the global `inbox` block (`url`, `token: !secret inbox_token`, `ops_channel: ops`) and an `inbox` target listed after `discord` on every task. Discord stays primary, so an inbox problem can't lose or duplicate anything. Check one task end to end with `uv run main.py --task <name> --verbose` (it also posts that task's new items to Discord). Checked with the weather task on 2026-12-14; now watching scheduled runs before stage 2.
2. [x] Inbox as primary: move `inbox` to the top of each task's `push` list. Skipped: a test push to a `test` channel looked good, so stage 3 went ahead directly.
3. [x] Drop the `discord` blocks from the live config (done 2026-12-14; the inbox is now every task's only, primary target).
4. [ ] Paused, commented-out tasks in the live config still push to `discord` only: give them an `inbox` target when they're resumed.
5. [ ] Remove the unused Discord webhooks from `secrets.yaml`, and delete the inbox's `test` channel.

### Open questions and follow-ups

- [x] Retry failed text reports: weather and finance save no state when the primary refuses the report, so the next run posts it again (same id, same inbox key). Research still saves state (`retry=False`): a retry re-runs the loop, and the answer is in the eval trace.
- [x] Per-item `priority`/`level` via `Item.meta`: the finance monitor posts a price-band exit at priority 5.
- [x] More `meta` via `Item.meta["fields"]`: listing price, fees, area, rooms and neighborhood; a ticker's price and weekly change (report) or its alerts (monitor). Monitor messages are titled by what fired.
- [x] A digest's three most cited sources as its `links`.
- Decided against: a per-ticker `key` for finance monitor alerts. Replacing a ticker's earlier alert would delete the history of its moves through the day, which is worth keeping.
- [x] `tags`: the inbox block's `tags`, the task's name, then the item's own (finance tickers, a listing's neighborhood). The feed name stays in `source`.
- [x] Smart weather: an anomalous day ahead posts as `warning` at priority 3 instead of the task's quiet default.
- [x] Research answers carry their three most cited sources as `links`.
- [x] Per-feed `inbox:` block (`priority`, `level`, `tags`) overriding the task's for that feed's items.
- [ ] Inbox side: filter a channel by tag (it shows them but doesn't filter yet).
- [x] Images: up to 4 per item by address (video thumbnails, feed images, listing photos); the inbox keeps its own copy. `ignore.image` still suppresses them, and past the image allowance a message goes without them.

### Possibilities

- Opened-message tracking as an implicit signal: decided against for now (noisy, and the inbox's read state is per channel, not per message).

## Curation feedback

Collecting since 2026-12-14: a curated task's inbox messages (items, and digest topics, now one message each) ask for like/dislike and a note; each run appends the answers to `<state_dir>/feedback/answers.jsonl`, joined with the sent log (`push/CLAUDE.md`, `feedback.py`). Nothing uses them yet. Uses, most valuable first:

- [ ] **Examples in the curate prompt.** A `## Owner feedback` section beside `## Filter criteria` with the task's recent labelled examples and their notes (cap ~30, decay ~60 days). Cheap, immediate, the model generalizes. Put it in the cache-stable prefix.
- [ ] **Topic muting through the coverage ledger.** Items already map to topics via the step-3 citations; store `topic` on state items (digest topics already carry it). A dislike on a topic marks it muted, or holds it to the freq 8+ bar (reversals/resolutions/ruptures only), reusing the escalation tiers. A like could lower its bar.
- [ ] **Suggested criteria, never auto-applied.** A weekly pass condenses the accumulated feedback into a proposed diff of the task's `criteria`, posted to `ops_channel`; the config stays the source of truth.
- [ ] **Ground truth for curation changes.** Feedback labels plus the eval traces under `evals/` make a regression set: `benchmark/` scores a curate prompt or model change against real verdicts.
- [ ] **Per-feed like/dislike ratio in `--stats`**, pointing at feeds to drop or to mark `curate.skip`.
- [ ] **Beyond curated tasks**: real-estate (a like = "more listings like this") and research. Weather and finance aren't worth it.
- [ ] **Inbox side**: answer from the push notification itself (notification actions), without opening the app.
- Decided against: surfacing rejected items for rescue. Feedback can only tighten curation, not catch false negatives; accepted for now.
