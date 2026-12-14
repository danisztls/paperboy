# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""LLM steps of a releases task: triage new changelog lines for urgency, summarize a digest.

Both fail open toward the digest: a triage that fails flags nothing (the lines wait for
the digest), and a summary that fails leaves the repo's raw lines in the digest.
"""

import logging

from pydantic import BaseModel, Field

from providers.llm.base import ModelHandle

log = logging.getLogger(__name__)

DEFAULT_URGENT = (
    "Security fixes (CVEs, vulnerabilities, leaks of credentials or fingerprints), "
    "breaking changes that stop an existing setup from working after upgrading, "
    "fixes for data loss or corruption, and removals or deprecations with a near deadline."
)

_TRIAGE = (
    "You triage software changelog lines for someone who follows these projects. Most lines "
    "can wait for a periodic digest. Flag a line as urgent only when it matches the criteria "
    "below and someone running the project would want to act before the next digest. Routine "
    "features, refactors, tests, CI, docs and minor fixes are never urgent. Flagging nothing "
    "is the usual answer.\n\nUrgent means: {criteria}\n\n"
    "For each project with urgent lines, return its repo, the ids of those lines, and a "
    "summary of at most 600 characters that says what changed, why it matters and what to do "
    "(which version to move to). Plain text, no preamble."
)

_DIGEST = (
    "You write the release-notes section of a digest for someone who follows {project}. "
    "Below are the changelog lines of the releases since the last digest, already stripped of "
    "lines reported before. Write a short Markdown summary: lead with breaking changes and "
    "required migrations, then notable features and fixes, grouped as a few bullets. Skip "
    "contributor credits, dependency bumps, CI, tests and refactors unless they change what a "
    "user sees. Keep pull-request numbers like (#123) for the items you mention. No heading, "
    "no preamble, at most 1200 characters."
)


class UrgentRepo(BaseModel):
    repo: str
    line_ids: list[int] = Field(default_factory=list)
    summary: str


class Triage(BaseModel):
    urgent: list[UrgentRepo] = Field(default_factory=list)


def _record(collector, call_id: str, title: str, instructions: str, prompt: str, out, trace):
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
    )


async def triage(
    groups: dict[str, list[tuple[int, str]]],
    handle: ModelHandle,
    *,
    criteria: str | None = None,
    analysis: bool = False,
    collector=None,
    task: str = "",
) -> list[UrgentRepo]:
    """The urgent lines among `groups` (repo → `(id, text)`), per repo with a summary.

    Ids not given for that repo are dropped. Empty on failure.
    """
    instructions = _TRIAGE.format(criteria=criteria or DEFAULT_URGENT)
    prompt = "\n\n".join(
        f"## {repo}\n" + "\n".join(f"[{i}] {text}" for i, text in lines)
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
    out: list[UrgentRepo] = []
    for u in result.urgent:
        valid = {i for i, _ in groups.get(u.repo, [])}
        ids = [i for i in u.line_ids if i in valid]
        if ids and u.summary.strip():
            out.append(UrgentRepo(repo=u.repo, line_ids=ids, summary=u.summary.strip()))
    return out


async def summarize_digest(
    project: str,
    lines: list[str],
    handle: ModelHandle | None,
    *,
    instructions: str | None = None,
    analysis: bool = False,
    collector=None,
    task: str = "",
) -> str | None:
    """A Markdown summary of one project's lines since the last digest, or None on failure."""
    if handle is None:
        return None
    system = _DIGEST.format(project=project)
    if instructions:
        system = f"{system} {instructions}"
    prompt = "\n".join(f"- {line}" for line in lines)
    trace: dict = {}
    resp = await handle.adapter.complete(
        prompt, model=handle.model, instructions=system, reasoning=handle.reasoning_for(analysis)
    )
    if resp is not None:
        trace = {
            "model_used": resp.model,
            "input_tokens": resp.input_tokens,
            "output_tokens": resp.output_tokens,
            "latency_s": resp.latency_s,
            "reasoning": resp.reasoning,
        }
    text = resp.text.strip() if resp and resp.text else None
    _record(collector, f"{task}:{project}", project, system, prompt, text, trace)
    return text
