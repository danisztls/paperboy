# TODO

## Inbox

The inbox is every live task's only target; Discord stays a supported target in code.

- [ ] Paused, commented-out tasks in the live config still push to `discord` only: give them an `inbox` target when they're resumed.
- [ ] Remove the unused Discord webhooks from `secrets.yaml`, and delete the inbox's `test` channel.
- Decided against: a per-ticker `key` for finance monitor alerts. Replacing a ticker's earlier alert would delete the history of its moves through the day, which is worth keeping.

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
- Decided against: opened-message tracking as an implicit signal, for now (noisy, and the inbox's read state is per channel, not per message).
