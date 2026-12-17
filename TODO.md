# TODO

## Inbox

- Decided against: a per-ticker `key` for finance monitor alerts. Replacing a ticker's earlier alert would delete the history of its moves through the day, which is worth keeping.

## Sources

- [ ] **Replace RSSHub with a page source over vasco.** Six feeds go through a local RSSHub (`127.0.0.1:1200`): Anthropic News, Engineering, Research and Red, The Batch, AP News. Its descriptions are whole articles. A `page: {name, url}` pull item would list the site's article links with vasco's `map` (its feed, sitemap or links from the listing page), fetch each new one through vascod (already used for summaries) for its title and text, and on its first run record what's there without posting, as releases do. `map` gives most links no date, so an item is dated when first seen. First check with `vasco map` that each of the six sites lists its articles cleanly; AP News is the likeliest to resist.

## Feedback

Collecting since 2026-12-14 from curated tasks, since 2026-12-15 from every task: each inbox message (items, and digest topics, now one message each) asks for like/dislike and a note, and the sent log keeps the body shown, so summaries and reports can be judged as well as curation; each run adds the answers to `<state_dir>/feedback/answers.jsonl`, joined with the sent log, one per message (`push/CLAUDE.md`, `feedback.py`); an answer is deleted from it once acted on. Nothing in the code uses them yet: feedback changes the rules, it is not memory the curator keeps. Uses, most valuable first:

- [ ] **Suggested criteria, never auto-applied.** Open answers condensed into general rules: a proposed diff of the task's `criteria` (or a release repo's `context`), applied only when approved, then the answers it covers deleted. Done by hand in a session for now (first on 2026-12-17: release summaries, message details, a digest discard rule); later a weekly pass posting the proposal to `ops_channel`. The config stays the source of truth.
- [ ] **Topic muting through the coverage ledger.** Items already map to topics via the step-3 citations; store `topic` on state items (digest topics already carry it). A dislike on a topic marks it muted, or holds it to the freq 8+ bar (reversals/resolutions/ruptures only), reusing the escalation tiers. A like could lower its bar.
- [ ] **Ground truth for curation changes.** Feedback labels plus the eval traces under `evals/` make a regression set: `benchmark/` scores a curate prompt or model change against real verdicts.
- [ ] **Per-feed like/dislike ratio in `--stats`**, pointing at feeds to drop or to mark `curate.skip`.
- [ ] **Summary quality.** Notes on summarized items (`summarized: true` in the sent entry) plus the summarize traces under `evals/` make a set to score summarize prompt or model changes against.
- [ ] **Uses beyond curation**: real-estate (a like = "more listings like this"), research answers, release digests.
- [ ] **Inbox side**: answer from the push notification itself (notification actions), without opening the app.
- Decided against: examples in the curate prompt and an "about me" profile. Both pile up specific facts and preferences that don't help the model decide; feedback is turned into general criteria instead.
- Decided against: surfacing rejected items for rescue. Feedback can only tighten curation, not catch false negatives; accepted for now.
- Decided against: opened-message tracking as an implicit signal, for now (noisy, and the inbox's read state is per channel, not per message).
