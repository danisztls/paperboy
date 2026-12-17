# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""LLM steps of a releases task: triage new changelog lines for urgency, summarize a digest.

Both fail open toward the digest: a triage that fails flags nothing (the lines wait for
the digest), and a summary that fails leaves the repo's raw lines in the digest.
"""

import logging
import re

from pydantic import BaseModel, Field

from process import length
from providers.llm.base import ModelHandle

log = logging.getLogger(__name__)

DEFAULT_URGENT = (
    "Security fixes (CVEs, vulnerabilities, leaks of credentials or fingerprints), "
    "breaking changes that stop an existing setup from working after upgrading, "
    "fixes for data loss or corruption, and removals or deprecations with a near deadline."
)

_PLAIN = (
    "Write for someone who uses the project, not someone who works on its code: say in plain "
    "words what changes for them, and explain or leave out internal names (modules, flags, "
    "APIs, platforms) they would not know. When you are told how they use the project, leave "
    "out what does not touch that use. The first line is the TL;DR: what this means for "
    'the reader and whether they need to do anything ("Nothing to do" is a fine answer).'
)

_TRIAGE = (
    "You triage software changelog lines for someone who follows these projects. Most lines "
    "can wait for a periodic digest. Flag a line as urgent only when it matches the criteria "
    "below, it affects the reader as they use the project (see the note under its heading, "
    "when there is one), and they would want to act before the next digest. Routine "
    "features, refactors, tests, CI, docs and minor fixes are never urgent. Flagging nothing "
    "is the usual answer.\n\nUrgent means: {criteria}\n\n"
    "For each project with urgent lines, return its repo, the ids of those lines, and a "
    "summary: the TL;DR line, then what changed and which version to move to, in a few short "
    "sentences. Plain text, no preamble. The bracketed ids are internal: never put them in "
    "the summary. " + _PLAIN + "\n\n" + length.directive(length.RELEASE_URGENT, "summary")
)

_DIGEST = (
    "You write the release-notes section of a digest for someone who follows {project}. "
    "Below are the changelog lines of the releases since the last digest, already stripped of "
    "lines reported before. Write a short Markdown summary: the TL;DR line, then a few bullets "
    "leading with breaking changes and required migrations, then notable features and fixes. "
    "Skip contributor credits, dependency bumps, CI, tests and refactors. No heading, no "
    "pull-request numbers (the full changelog is attached below the summary), no preamble. "
    + _PLAIN
    + "{context}\n\n"
    + length.directive(length.RELEASE_DIGEST)
)

# A bracketed line id echoed into a summary despite the prompt, like "(6)" or "(114, 249)".
_ECHOED_IDS = re.compile(r"\s?\((\d+(?:,\s*\d+)*)\)")


def _heading(repo: str, context: str | None) -> str:
    return f"## {repo}" + (f"\nHow the reader uses it: {context}" if context else "")


def _strip_ids(summary: str, ids: set[int]) -> str:
    """`summary` without parenthesized numbers that are all line ids given to the triage."""

    def drop(m: re.Match) -> str:
        nums = {int(n) for n in re.split(r",\s*", m.group(1))}
        return "" if nums <= ids else m.group(0)

    return _ECHOED_IDS.sub(drop, summary)


class UrgentRepo(BaseModel):
    repo: str
    line_ids: list[int] = Field(default_factory=list)
    summary: str
    additions: list[length.Addition] = Field(default_factory=list)  # eval log only


class Triage(BaseModel):
    urgent: list[UrgentRepo] = Field(default_factory=list)


def _record(
    collector, call_id: str, title: str, instructions: str, prompt: str, out, trace, additions=None
):
    if collector is None:
        return
    collector.record_summarization(
        call_id,
        title,
        None,
        None,
        instructions,
        prompt,
        out,
        model_used=trace.get("model_used"),
        input_tokens=trace.get("input_tokens"),
        output_tokens=trace.get("output_tokens"),
        latency_s=trace.get("latency_s"),
        reasoning=trace.get("reasoning"),
        additions=additions,
    )


async def triage(
    groups: dict[str, list[tuple[int, str]]],
    handle: ModelHandle,
    *,
    criteria: str | None = None,
    contexts: dict[str, str] | None = None,
    analysis: bool = False,
    collector=None,
    task: str = "",
) -> list[UrgentRepo]:
    """The urgent lines among `groups` (repo → `(id, text)`), per repo with a summary.

    `contexts` (repo → how the reader uses it) goes under each repo's heading. Ids not given
    for that repo are dropped, and ids echoed into a summary are removed. Empty on failure.
    """
    contexts = contexts or {}
    instructions = _TRIAGE.format(criteria=criteria or DEFAULT_URGENT)
    prompt = "\n\n".join(
        _heading(repo, contexts.get(repo)) + "\n" + "\n".join(f"[{i}] {text}" for i, text in lines)
        for repo, lines in groups.items()
    )
    trace: dict = {}
    result = await handle.adapter.complete_structured(
        prompt,
        Triage,
        model=handle.model,
        instructions=instructions,
        reasoning=handle.reasoning_for(analysis),
        trace=trace,
    )
    _record(
        collector,
        f"{task}:triage",
        "release triage",
        instructions,
        prompt,
        result.model_dump_json() if result else None,
        trace,
    )
    if result is None:
        log.warning("[%s] Release triage failed; everything waits for the digest", task)
        return []
    given = {i for lines in groups.values() for i, _ in lines}
    out: list[UrgentRepo] = []
    for u in result.urgent:
        valid = {i for i, _ in groups.get(u.repo, [])}
        ids = [i for i in u.line_ids if i in valid]
        summary = _strip_ids(u.summary, given)
        if ids and summary.strip():
            out.append(u.model_copy(update={"line_ids": ids, "summary": summary.strip()}))
    return out


async def summarize_digest(
    project: str,
    lines: list[str],
    handle: ModelHandle | None,
    *,
    context: str | None = None,
    instructions: str | None = None,
    analysis: bool = False,
    collector=None,
    task: str = "",
) -> str | None:
    """A Markdown summary of one project's lines since the last digest, or None on failure.

    `context` says how the reader uses the project.

    The summary's sentences past its length floor, each with what it adds, go to the eval log.
    """
    if handle is None:
        return None
    note = f"\n\nHow the reader uses {project}: {context}" if context else ""
    system = _DIGEST.format(project=project, context=note)
    if instructions:
        system = f"{system} {instructions}"
    prompt = "\n".join(f"- {line}" for line in lines)
    trace: dict = {}
    result = await handle.adapter.complete_structured(
        prompt,
        length.BudgetedText,
        model=handle.model,
        instructions=system,
        reasoning=handle.reasoning_for(analysis),
        trace=trace,
    )
    text = (result.text.strip() if result else "") or None
    additions = length.additions_record(result.additions) if result else None
    _record(collector, f"{task}:{project}", project, system, prompt, text, trace, additions)
    return text
