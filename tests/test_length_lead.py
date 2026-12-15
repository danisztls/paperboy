# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for cutting text nobody wrote to a budget down to its lead."""

from process.length import lead


def test_text_that_fits_is_unchanged():
    assert lead("Short.", 100) == "Short."
    assert lead(None, 100) is None


def test_cut_at_the_last_paragraph_break():
    text = "A first paragraph, past half the limit.\nA second one, which runs on " + "x" * 100
    assert lead(text, 60) == "A first paragraph, past half the limit. …"


def test_cut_at_the_last_sentence_when_there_is_no_paragraph_break():
    text = "One sentence here. Another sentence follows. " + "word " * 40
    out = lead(text, 60)
    assert out == "One sentence here. Another sentence follows. …"
    assert len(out) <= 60


def test_cut_at_a_word_and_never_past_the_limit():
    text = "word " * 100
    out = lead(text, 50)
    assert out.endswith(" …") and len(out) <= 50 and "wor …" not in out


def test_one_long_word_is_cut_hard():
    out = lead("x" * 200, 50)
    assert out == "x" * 48 + "…"
