# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Which coverage topics a curate call sees (process/recall.py)."""

from datetime import UTC, datetime, timedelta

from pipeline import Item
from process import recall
from process.curate import _build_curate_instructions
from process.recall import select_ledger, select_related

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)


def _topic(tid, label, state, days_ago, log=()):
    seen = (NOW - timedelta(days=days_ago)).isoformat()
    return {
        "id": tid,
        "label": label,
        "state": state,
        "first_seen": seen,
        "last_seen": seen,
        "frequency": max(1, len(log)),
        "log": [{"at": seen, "text": t} for t in log],
    }


def _item(title, body=""):
    return Item(id=title, title=title, source="Feed", body=body)


def test_an_old_topic_comes_back_when_an_item_matches_it(monkeypatch):
    """The ledger used to drop topics for space, so an old story that resurfaced was briefed as
    new. With more topics than fit, the one an item matches is shown, with its history."""
    monkeypatch.setattr(recall, "LEDGER_PROMPT_CHARS", 600)
    filler = [_topic(f"f{n}", f"Filler topic {n}", "Nothing much.", n + 1) for n in range(10)]
    old = _topic(
        "rio-doce",
        "Contaminação química no Rio Doce",
        "Captação suspensa em Baixo Guandu.",
        40,
        log=["Captação suspensa.", "Captação retomada após laudo."],
    )
    items = [_item("Rio Doce: nova contaminação química detectada", "Captação suspensa de novo.")]
    chosen = select_ledger(filler + [old], items, now=NOW)
    shown = {e["id"]: e for e in chosen}
    assert "rio-doce" in shown and len(shown["rio-doce"]["log"]) == 2
    assert len(chosen) < 11  # the budget held: the oldest filler was left out
    assert all("log" not in e for e in chosen if e["id"] != "rio-doce")  # filler stays compact


def test_recent_topics_are_always_shown_and_filler_words_do_not_match(monkeypatch):
    """Dedup and the daily cap need what was sent in the last days, whatever the batch says.
    An item sharing only weekdays and a year with a topic is not about it."""
    monkeypatch.setattr(recall, "LEDGER_PROMPT_CHARS", 1)
    recent = _topic("today", "Selic decision", "Held at 14%.", 0)
    unrelated = _topic(
        "agenda", "Agenda do Congresso", "Votações nesta quinta-feira de 2026.", 30, log=["a", "b"]
    )
    items = [_item("Indicadores saem nesta quinta-feira", "Calendário de 2026")]
    assert [e["id"] for e in select_ledger([unrelated, recent], items, now=NOW)] == ["today"]


def test_related_topics_from_other_tasks_reach_the_prompt_as_context_only():
    other = _topic("ucrania", "Rússia–Ucrânia cessar-fogo", "Troca de prisioneiros.", 2)
    noise = _topic("santo", "São Sabas de Capadócia", "Morreu aos 94 anos.", 1)
    items = [_item("Rússia e Ucrânia ampliam cessar-fogo", "Nova troca de prisioneiros")]
    related = select_related([("news", other), ("faith", noise)], items)
    assert [(t, e["id"]) for t, e in related] == [("news", "ucrania")]
    prompt = _build_curate_instructions(
        {"criteria": "c"},
        language="PT-BR",
        ledger=None,
        related=related,
        extra_instructions=None,
        explain=False,
    )
    assert "NOT for dedup" in prompt and "task=news" in prompt
