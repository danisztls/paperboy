# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Unit tests for the coverage merge (tasks/feed_state.apply_coverage): active ledger + rollups."""

from datetime import UTC, datetime, timedelta

from pipeline import Citation, CoverageUpdate, CurateResult, Item
from tasks.feed_state import LEDGER_ACTIVE_DAYS, LOG_MAX_ENTRIES, apply_coverage
from tasks.feeds import _select_passing

# Dynamic so seeded/continued topics land inside the LEDGER_ACTIVE_DAYS window
# regardless of when the suite runs (a fixed date here is a time bomb).
NOW = datetime.now(UTC).isoformat()


def _cu(continues, label, state, citations=()):
    return CoverageUpdate(
        continues=continues, label=label, state=state, citations=list(citations), section=None
    )


def _ledger(prev):
    return {"ledger": prev}


def test_new_topic_seeded_with_frequency_one():
    cov = apply_coverage({}, [_cu(None, "US–Iran war", "Ceasefire signed.")], NOW)
    assert len(cov["ledger"]) == 1
    e = cov["ledger"][0]
    assert e["id"] == "us-iran-war"  # slug of the label
    assert e["frequency"] == 1
    assert e["first_seen"] == NOW and e["last_seen"] == NOW
    assert e["state"] == "Ceasefire signed."
    assert cov["rollups"] == []


def test_slug_transliterates_accents():
    cov = apply_coverage({}, [_cu(None, "Eleição presidencial no Peru 2026", "x")], NOW)
    assert cov["ledger"][0]["id"] == "eleicao-presidencial-no-peru-2026"


def test_continuation_bumps_frequency_preserves_first_seen():
    prev = [
        {
            "id": "us-iran-war",
            "label": "US–Iran war",
            "state": "old state",
            "first_seen": "2026-06-10T00:00:00+00:00",
            "last_seen": "2026-06-15T00:00:00+00:00",
            "frequency": 3,
        }
    ]
    e = apply_coverage(_ledger(prev), [_cu("us-iran-war", "US–Iran war", "Strait reopened.")], NOW)[
        "ledger"
    ][0]
    assert e["frequency"] == 4
    assert e["state"] == "Strait reopened."  # state refreshed
    assert e["last_seen"] == NOW
    assert e["first_seen"] == "2026-06-10T00:00:00+00:00"  # preserved


def test_new_topic_with_colliding_slug_merges_not_duplicates():
    prev = [
        {
            "id": "us-iran-war",
            "label": "US–Iran war",
            "state": "old",
            "first_seen": NOW,
            "last_seen": "2026-06-15T00:00:00+00:00",
            "frequency": 1,
        }
    ]
    # continues=None, but the label slugifies to the existing id → merge into it.
    ledger = apply_coverage(_ledger(prev), [_cu(None, "US Iran war", "update")], NOW)["ledger"]
    assert len(ledger) == 1
    assert ledger[0]["frequency"] == 2


def test_dormant_topic_evicted_and_folded_into_rollup():
    old_ts = (datetime.now(UTC) - timedelta(days=LEDGER_ACTIVE_DAYS + 2)).isoformat()
    prev = [
        {
            "id": "stale",
            "label": "Stale topic",
            "state": "x",
            "first_seen": old_ts,
            "last_seen": old_ts,
            "frequency": 5,
        },
        {
            "id": "fresh",
            "label": "Fresh",
            "state": "y",
            "first_seen": old_ts,
            "last_seen": NOW,
            "frequency": 1,
        },
    ]
    cov = apply_coverage(_ledger(prev), [], NOW)  # no updates this run
    assert {e["id"] for e in cov["ledger"]} == {"fresh"}  # stale left the active ledger
    # ...and folded into a month rollup bucket keyed by its last_seen month, freq preserved.
    bucket = next(r for r in cov["rollups"] if r["period"] == old_ts[:7])
    rolled = next(t for t in bucket["topics"] if t["id"] == "stale")
    assert rolled["frequency"] == 5 and rolled["label"] == "Stale topic"


def test_rollups_carry_forward_across_runs():
    prev = {
        "ledger": [],
        "rollups": [
            {
                "period": "2026-04",
                "topics": [{"id": "old", "label": "Old arc", "state": "z", "frequency": 9}],
            }
        ],
    }
    cov = apply_coverage(prev, [_cu(None, "New thing", "fresh state")], NOW)
    assert any(r["period"] == "2026-04" for r in cov["rollups"])  # prior rollup preserved
    assert cov["ledger"][0]["id"] == "new-thing"  # new active topic added


def test_digest_topics_carry_the_ledger_id_they_get():
    prev = {
        "ledger": [
            {
                "id": "us-iran",
                "label": "US–Iran",
                "frequency": 3,
                "first_seen": "2026-12-01T08:00:00+00:00",
                "last_seen": "2026-12-13T08:00:00+00:00",
            }
        ]
    }
    coverage = [
        CoverageUpdate(
            continues="us-iran", label="US–Iran war", state="Talks resumed.", citations=[]
        ),
        CoverageUpdate(continues="made-up", label="Eleição 2026", state="s", citations=[]),
        CoverageUpdate(continues=None, label="Eleição 2026", state="s", citations=[]),
    ]
    result = CurateResult(items=[], coverage=coverage, cite_map={})
    _, _, memory, _, _ = _select_passing(result, [], explain=False, ledger=prev["ledger"])
    assert [(p.topic, p.label) for p in memory] == [
        ("us-iran", "US–Iran war"),
        ("eleicao-2026", "Eleição 2026"),
        ("eleicao-2026", "Eleição 2026"),
    ]
    ledger_ids = {
        e["id"] for e in apply_coverage(prev, coverage, "2026-12-14T00:00:00+00:00")["ledger"]
    }
    assert {p.topic for p in memory} <= ledger_ids
    # Each topic says what the ledger knew of it before this run.
    ((label, text),) = memory[0].details
    assert label == "Ledger"
    assert text == (
        "Continues `us-iran`: covered 3 times since 2026-12-01, last on 2026-12-13."
        "\n\nState now:\nTalks resumed."
    )
    assert memory[1].details[0].text.startswith("New topic `eleicao-2026`, first covered now.")


def test_a_digest_topic_says_why_from_the_reasons_of_the_items_it_cites():
    """A digest topic had only its ledger history as details; the reader asked why it was sent.
    Its "Why" is the curate reason of each cited item, by source when several differ."""

    def item(n, source, reason, passes=True):
        url = f"https://example.org/{n}"
        it = Item(id=url, title=f"T{n}", source=source, url=url)
        it.filter_pass, it.filter_reason = passes, reason
        return it

    items = [
        item(1, "A", "Rate cut hits loans."),
        item(2, "B", "Rate cut hits loans."),
        item(3, "C", "Markets moved."),
        item(4, "D", "Off topic.", passes=False),
    ]
    cite_map = {i: Citation(it.source, it.url) for i, it in enumerate(items)}
    coverage = [
        CoverageUpdate(continues=None, label="Selic", state="Cut.", citations=[0]),
        CoverageUpdate(continues=None, label="Selic 2", state="Cut.", citations=[0, 1, 2]),
        CoverageUpdate(continues=None, label="Other", state="s", citations=[3]),
    ]
    result = CurateResult(items=items, coverage=coverage, cite_map=cite_map)
    _, _, memory, _, _ = _select_passing(result, [], explain=False)
    assert [d.label for d in memory[0].details] == ["Why", "Ledger"]
    assert memory[0].details[0].text == "Rate cut hits loans."
    assert memory[1].details[0].text == "- A: Rate cut hits loans.\n- C: Markets moved."
    assert [d.label for d in memory[2].details] == ["Ledger"]  # a failed item gives no reason


def test_each_touch_logs_a_dated_instalment_with_its_sources():
    """The ledger overwrote `state` on every touch, so the curator judged a topic's trajectory
    from one snapshot. Each touch now logs what was new, when, and from which sources."""
    cite_map = {
        0: Citation("G1", "https://g1.example/a"),
        1: Citation("Reuters", "https://reuters.example/b"),
    }
    first = apply_coverage({}, [_cu(None, "Selic", "Cut to 14%.", citations=[0])], NOW, cite_map)
    update = CoverageUpdate(
        continues="selic",
        label="Selic",
        state="Cut to 14%, then 13.5%.",
        citations=[0, 1],
        update="Cut again to 13.5%.",
    )
    later = datetime.now(UTC).isoformat()
    e = apply_coverage(first, [update], later, cite_map)["ledger"][0]
    assert e["log"] == [
        {"at": NOW, "text": "Cut to 14%.", "sources": ["G1"], "urls": ["https://g1.example/a"]},
        {
            "at": later,
            "text": "Cut again to 13.5%.",  # the delta, not the folded state
            "sources": ["G1", "Reuters"],
            "urls": ["https://g1.example/a", "https://reuters.example/b"],
        },
    ]
    assert e["state"] == "Cut to 14%, then 13.5%."


def test_the_log_keeps_only_the_latest_instalments():
    cov: dict = {}
    for n in range(LOG_MAX_ENTRIES + 2):
        cov = apply_coverage(cov, [_cu("t", "T", f"state {n}")], NOW)
    log = cov["ledger"][0]["log"]
    assert [x["text"] for x in log] == [f"state {n}" for n in range(2, LOG_MAX_ENTRIES + 2)]
