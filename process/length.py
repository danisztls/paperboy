# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Length budgets for LLM-written text: a floor to aim for and a ceiling to justify reaching.

A single cap reads as a target, so every text swells toward it. Instead the model aims for
the floor and may go past it, up to the ceiling, only for sentences that each add something
the reader would otherwise miss. It names what each of those sentences adds in `additions`,
which is kept in the eval log (never shown to the reader), so the extra length can be judged.
"""

from typing import NamedTuple

from pydantic import BaseModel, Field


class Budget(NamedTuple):
    floor: int  # characters
    ceiling: int


SUMMARY = Budget(600, 1600)  # a feed entry's summary
RELEASE_URGENT = Budget(300, 800)  # an urgent release alert
RELEASE_DIGEST = Budget(500, 1500)  # one repo's release digest


class Addition(BaseModel):
    sentence: str = Field(description="A sentence of the text past the floor, as written there.")
    adds: str = Field(description="What it tells the reader that the text before it does not.")


class BudgetedText(BaseModel):
    text: str
    additions: list[Addition] = Field(
        default_factory=list,
        description="One entry per sentence past the floor; empty when the text stays within it.",
    )


def directive(budget: Budget, field: str = "text") -> str:
    """The prompt's length rule for `field`, with `additions` to account for going past it."""
    floor, ceiling = budget
    return (
        f"Length of `{field}`: aim for about {floor} characters. You may go past that, up to "
        f"{ceiling}, only when each sentence beyond {floor} adds something the reader would "
        "otherwise miss: a figure, a consequence, a condition, who or when. Never to restate, "
        "add background or hedge. For each sentence past the floor, list it in `additions` "
        "with what it adds; if you cannot say what a sentence adds, leave it out. Leave "
        "`additions` empty when the text stays within the floor."
    )


def additions_record(additions: list[Addition]) -> list[dict] | None:
    """`additions` as eval-log JSON, or None when the text stayed within its floor."""
    return [a.model_dump() for a in additions] or None
