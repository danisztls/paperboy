# push/

Target implementations. Each implements `pipeline.Target.push(ctx, cfg, session) → set[str]` returning IDs of items that failed.

## `discord.py` — Discord webhook targets

- `DiscordEmbedTarget` — each item as a Discord embed, title cut to Discord's 256 characters and body to 512 (`_BODY_MAX`; pull no longer cuts, so the inbox gets bodies whole). The embed image is `Item.image` (set during pull from the feed entry or during summarize from the article's `og:image`); `item.meta["skip_image"]` (from task/feed/global `ignore.image`) suppresses it. When `Item.images` has more than one URL, the target sends up to 4 embeds sharing `Item.url` — Discord merges them into one visual embed with a gallery layout (title/description/footer live on the first embed only). Falls back to a single-image embed when `Item.url` is missing or only one image is available. Image URLs that aren't absolute `http(s)` are dropped (logged at WARNING) so a malformed/relative URL degrades to a no-image embed instead of a `400 Invalid Form Body` that would fail the whole post.
- `DiscordTextTarget` — each item's body as plain text (truncated to 2000 chars), with the title on top as a `## ` heading when the item sets `meta["heading"]` (finance: the inbox shows the title itself, so the body doesn't repeat it).
- `DiscordMarkdownTarget` — each item as `## [title](<url>) source\nbody` (markdown, no embed; body cut to 512 like the embed's).
- `DiscordDigestTarget` — renders each `MemoryParagraph` to plain text with source links appended (`[[Source](<url>)]`), posts as ≤2000-char chunks.

All use `_post_webhook` which retries once on 429.

## `inbox.py` — notification inbox targets

Posts to the publish API of the inbox at `~/Dev/me/posix/inbox` (`POST <url>/<channel>`, bearer token; its `docs/publishing.md` is the contract). The push block is `inbox: {channel, url?, token?, priority?, level?, tags?}`; `url` and `token` fall back to the global `inbox` block (which `tasks.delivery.deliver` passes in as `cfg["_global_inbox"]`), then `INBOX_URL` / `INBOX_TOKEN` (`server()`). `priority` and `level` are set per task (a task is either alerts or reports); an item's `meta["priority"]` / `meta["level"]` override them for that message (the finance monitor posts a price-band exit at priority 5). `post_envelope` never lets images hold a message back: a 507, or a 429 without `Retry-After` (the daily image allowance, not the per-minute limit), on an envelope with images resends it without them; the answer's `warnings` (images that became links) are logged. Fields are cut to the inbox's limits (title 250 characters, body 32 KB, meta text 500) rather than refused.

- `InboxItemTarget` — each item as one message, oldest first: title, body, source, the item's URL then its `meta["links"]` (`{url, label?}`, research sources) as links (3 at most, non-`http(s)` and duplicates dropped), up to 4 `images` by address (`Item.images`, else `Item.image`; alt = the title; none when `meta["skip_image"]`, i.e. `ignore.image`; the inbox fetches and keeps its own copy), `published` as `time`, the task's `priority`/`level`, and a `key` = `message_key(task, id)`. The key makes a re-post replace the earlier message instead of duplicating it: feed and listing items have their URL as id; weather and finance reports have the date as id, so a same-day rerun replaces that day's report; finance alerts (timestamp id) and research answers (`<task>:<timestamp>` id) never collide. The message's `meta` is the item's `meta["fields"]` (a flat dict a source fills: listing price/area/rooms, a ticker's price and change; `None`, lists and dicts dropped, 20 keys at most) plus the curate reason as `why`. `tags` (`_tags`) are the block's `tags`, then the task's name, then the item's `meta["tags"]` (finance tickers, a listing's neighborhood), each made one word (spaces → `-`), cut to 32 characters, deduplicated, 10 at most. A digest gets only the configured tags: its `source` is already the task's name. A refused item is logged and returned as failed (its url, or its id when it has none); the rest still post.
- `InboxDigestTarget` — the memory digest as one message per topic (`MemoryParagraph`), titled by the topic's `label` (the date when it has none; the task's name is its `source`), its paragraph with citation links as the body (one per URL; a source cited more than once in a paragraph is numbered, `AP 1`, `AP 2`), its `section` as a tag (inherited by the topics after the first of a group). No `links`: they would repeat the body's citations, and without them the notification opens the topic rather than one article. Its key is `message_key(task, "<local date>:<topic id>")`, so a same-day rerun replaces a topic instead of repeating it. Unlike Discord's, a topic is never split by length. A refused topic is logged, the rest are still posted, then the target raises.

A curated task's messages (items and topics alike, `push.feedback.wants_feedback`) carry `feedback: FEEDBACK_OFFER` (like, dislike, a note) and are logged as posted, see `feedback.py`.

Both retry once on 429, and item posts are paced `PACE_SECONDS` (1 s) apart to stay under the inbox's 60 messages a minute per token. `InboxDigestTarget` raises when any topic is refused so it can be a task's primary target. Which target is primary, and what happens to the others, is decided in `tasks/delivery.py`, not here.

## `feedback.py` — the inbox's feedback answers

Collection only: nothing reads the answers yet (ideas in `TODO.md`). The inbox side is generic (its `docs/publishing.md`, _Feedback_): an envelope's `feedback: {choices, note}` asks, `GET /feedback?after=<seq>` reads answers back by cursor, each change arriving again with a higher `seq`.

- `FEEDBACK_OFFER` — `{"choices": ["like", "dislike"], "note": true}`; `wants_feedback(task_cfg)` — curated tasks only, for now.
- `record_sent(dir, entries)` — the inbox targets append each message that asked to `<state_dir>/feedback/sent.jsonl`: its `key` (a hash, so it can't be read back), `task`, `kind` (`item` with id/url/title/source/curate reason, or `topic` with the topic id, its text and cited urls). The dir reaches targets as `cfg["_feedback_dir"]` (`RunContext.feedback_dir`, injected by `tasks.delivery.deliver`); None logs nothing.
- `collect_feedback(session, config, dir)` — run by `main._async_main` before the tasks (not under `--analysis`): for every inbox server (url + token) the config posts to, reads the answers after the highest `seq` already in `answers.jsonl` for that server, following `more`, and appends each as `{server, seq, message, channel, key, title, source, choice, note, at, sent}`, `sent` being its `sent.jsonl` entry or null. `server` is the url and a hash of the token, never the token. Sent entries older than `SENT_KEEP_DAYS` (60) are dropped then; answers are kept. A failed read only warns.

## `ops.py` — the run's own errors

`ErrorBuffer` is a logging handler `main._async_main` puts on the root logger for the task run (gather through `merge_task_results`, so task crashes count). `report_errors(session, config, buffer, run_label)` then posts every ERROR record as one `level: error` message, `paperboy: N errors · <run time>`, to the global `inbox.ops_channel` (first 50 lines, first line of each message). Nothing is sent without errors or an ops channel; a failure to report only warns.

## `file.py` — file-based targets

Path is expanded (`~`, env vars) and parent dirs are created on first write. The file extension picks the format: `.md` for markdown (default behavior), `.jsonl` for one JSON object per line. Anything else fails at config validation.

- `FileItemTarget` — `.md`: appends each item as `## [Title](url)\n*source · date*\n\nbody\n\n---` blocks. `.jsonl`: appends one JSON object per item with all non-`None` `Item` fields (`published` as ISO 8601, empty `meta` dropped).
- `FileDigestTarget` — `.md`: renders each `MemoryParagraph` to markdown with source links appended (`[Source](url)`), then appends `## YYYY-MM-DD\n\ndigest text\n\n---`. `.jsonl`: appends one JSON record per run, shape `{date, paragraphs: [{text, section?, citations?: [{source, url?}, ...]}, ...]}`.
