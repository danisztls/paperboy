# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Pick which coverage-ledger topics a curate call sees, within a fixed prompt budget.

The ledger keeps far more topics than fit in a prompt, so each call gets a selection:
this task's recently touched topics always (dedup and the daily cap need them), then the
topics that best match this batch's items (shared words, weighed by IDF), with their dated
history, then the rest of this task's topics by recency, one compact entry each, until the
budget is spent. Other tasks' topics that match an item come in as related context,
under their own smaller budget. All of it is plain text matched against plain text: no
entities, no embeddings.
"""

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from pipeline import Item

RECENT_DAYS = 3  # this task's topics touched this recently are always shown
LEDGER_PROMPT_CHARS = 22_000  # budget for this task's topics: what the whole 60-topic ledger cost
RELATED_PROMPT_CHARS = 4_000  # budget for other tasks' matching topics
MATCHES_PER_ITEM = 3  # best-matching topics taken per item
MIN_SHARED_TERMS = 2  # a match shares this many distinct words with the topic's text
LABEL_SHARED_TERMS = 2  # ... this many of them from the topic's label
ITEM_DESCRIPTION_MATCHED = 300  # chars of an item's description matched (past it, filler)
HISTORY_SHOWN = 3  # dated log entries rendered per topic
HISTORY_TEXT_MAX = 160  # chars per rendered log entry

_TOKEN = re.compile(r"[a-z0-9]+")
# Function words in the languages the feeds use (en, pt); everything else is weighed by IDF.
_STOP = frozenset(
    """
    the and for with from that this was were are has have had its into over after about
    than then they their them will would could should been being also more most such
    what when where which while who whom why how not but all any can may new says said
    que com por para uma uns umas dos das nos nas pelo pela pelos pelas como mais mas
    sao ser foi sua seu suas seus isso este esta esse essa entre sobre apos ate sem
    tem ter nao diz disse ainda tambem quando onde qual quem
    """.split()
)


def tokens(text: str) -> list[str]:
    """Accent-folded, lowercased word tokens of 3+ chars, minus function words."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    folded = "".join(c for c in nfkd if not unicodedata.combining(c)).casefold()
    return [t for t in _TOKEN.findall(folded) if len(t) >= 3 and t not in _STOP]


def topic_text(entry: dict) -> str:
    """The text a topic is matched on: its label, state and logged instalments."""
    parts = [entry.get("label", ""), entry.get("state", "")]
    parts.extend(e.get("text", "") for e in entry.get("log", []))
    return " ".join(p for p in parts if p)


def item_text(item: Item) -> str:
    """The text an item is matched on: its title and the opening of its description."""
    desc = (item.summary or item.body or "")[:ITEM_DESCRIPTION_MATCHED]
    return f"{item.title} {desc}"


def render_topic(entry: dict, *, task: str | None = None) -> str:
    """One topic as prompt text: header line, state, then its last dated instalments."""
    head = (
        f"- id={entry['id']} | freq={entry.get('frequency', 1)} "
        f"| since={str(entry.get('first_seen', ''))[:10]} "
        f"| last={str(entry.get('last_seen', ''))[:10]}"
    )
    if task:
        head += f" | task={task}"
    lines = [f"{head} | {entry.get('label', '')}", f"    {entry.get('state', '')}"]
    for e in entry.get("log", [])[-HISTORY_SHOWN:]:
        text = e.get("text", "")
        if len(text) > HISTORY_TEXT_MAX:
            text = text[:HISTORY_TEXT_MAX].rstrip() + "…"
        sources = ", ".join(e.get("sources", []))
        lines.append(
            f"    {str(e.get('at', ''))[:10]}: {text}" + (f" ({sources})" if sources else "")
        )
    return "\n".join(lines)


def _matches(pool: list[dict], items: list[Item]) -> list[int]:
    """Indexes into `pool` of each item's best-matching topics, best first, deduplicated.

    A match shares MIN_SHARED_TERMS words with the topic's text, LABEL_SHARED_TERMS of them
    from its label (the topic's stable name): sharing only filler (weekdays, years, "model")
    is how unrelated stories look alike. Words are weighed by IDF over the topics and the
    items together, so what every news item says weighs little.
    """
    if not pool or not items:
        return []
    docs = [set(tokens(topic_text(e))) for e in pool]
    labels = [set(tokens(e.get("label", ""))) for e in pool]
    queries = [set(tokens(item_text(it))) for it in items]
    df: Counter = Counter()
    for terms in docs + queries:
        df.update(terms)
    n = len(docs) + len(queries)
    idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
    hits: dict[int, float] = {}
    for q in queries:
        scored = []
        for i, doc in enumerate(docs):
            shared, named = q & doc, q & labels[i]
            if len(shared) >= MIN_SHARED_TERMS and len(named) >= LABEL_SHARED_TERMS:
                scored.append((sum(idf[t] for t in shared) + sum(idf[t] for t in named), i))
        for score, i in sorted(scored, reverse=True)[:MATCHES_PER_ITEM]:
            hits[i] = max(hits.get(i, 0.0), score)
    return sorted(hits, key=lambda i: -hits[i])


def _seen(entry: dict) -> datetime:
    try:
        return datetime.fromisoformat(entry.get("last_seen", ""))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)


def _compact(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k != "log"}


def select_ledger(
    ledger: list[dict], items: list[Item], *, now: datetime | None = None
) -> list[dict]:
    """This task's topics for the prompt, within LEDGER_PROMPT_CHARS.

    First the topics touched in the last RECENT_DAYS and those matching this batch, then the
    rest by recency. Only matching topics with two or more instalments keep their history:
    that is where the model weighs whether an item advances a story, and a single instalment
    repeats the state. The rest stay one compact entry each, which keeps the ledger broad: an
    item in another language than the label won't match, and dedup then rests on the topic
    being shown at all. Returned most recently seen first.
    """
    if not ledger:
        return []
    now = now or datetime.now(UTC)
    recent_cutoff = now - timedelta(days=RECENT_DAYS)
    by_recency = sorted(range(len(ledger)), key=lambda i: _seen(ledger[i]), reverse=True)
    matched = _matches(ledger, items)
    with_history = {i for i in matched if len(ledger[i].get("log", [])) >= 2}
    recent = [i for i in by_recency if _seen(ledger[i]) >= recent_cutoff]

    chosen: dict[int, dict] = {}
    used = 0
    for i in recent + matched + by_recency:
        if i in chosen:
            continue
        entry = ledger[i] if i in with_history else _compact(ledger[i])
        cost = len(render_topic(entry)) + 1
        if used + cost > LEDGER_PROMPT_CHARS and chosen:
            continue
        chosen[i] = entry
        used += cost
    return [chosen[i] for i in sorted(chosen, key=lambda i: _seen(ledger[i]), reverse=True)]


def select_related(others: Iterable[tuple[str, dict]], items: list[Item]) -> list[tuple[str, dict]]:
    """Other tasks' topics matching this batch, as (task name, topic), within their budget."""
    pool = list(others)
    if not pool or not items:
        return []
    chosen: list[tuple[str, dict]] = []
    used = 0
    for i in _matches([e for _, e in pool], items):
        task, entry = pool[i]
        cost = len(render_topic(entry, task=task)) + 1
        if used + cost > RELATED_PROMPT_CHARS:
            continue
        chosen.append((task, entry))
        used += cost
    return chosen
