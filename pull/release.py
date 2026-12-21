# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""GitHub releases: fetch a repo's releases and break their notes into changelog lines.

Release notes are often cumulative (each prerelease repeats everything since the last
stable), so the unit paperboy tracks is the changelog line, keyed by its pull request
when it names one. `tasks/releases.py` keeps the keys already reported and only ever
hands the LLM lines it has not seen.
"""

import logging
import os
import re
from dataclasses import dataclass, field

import aiohttp

from constants import USER_AGENT
from transient import transient_status

log = logging.getLogger(__name__)

API = "https://api.github.com/repos/{repo}/releases?per_page={n}"
PER_PAGE = 30
LINE_MAX = 300  # characters kept of one changelog line
LINES_PER_RELEASE = 400

_SKIP_SECTIONS = re.compile(r"new contributors|contributors|assets|checksums|sha256", re.I)
_PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/(\d+)")
_PR_REF = re.compile(r"(?:\(|\bin )#(\d+)\)?")
_BY_IN = re.compile(r"\s+by @[\w-]+(?:\[bot\])?(?= in #\d+|$)")
_ADMONITION = re.compile(r"^\s*\[!\w+\]\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")


@dataclass
class Release:
    tag: str
    name: str
    url: str
    published: str | None
    prerelease: bool
    lines: list[tuple[str, str]] = field(default_factory=list)  # (key, text)


def _clean(line: str) -> str:
    line = re.sub(r"^(?:>\s*)+", "", line)
    if _ADMONITION.match(line):
        return ""
    line = _BULLET.sub("", line).strip()
    line = _PR_URL.sub(lambda m: f"#{m.group(1)}", line)
    line = _BY_IN.sub("", line)
    line = re.sub(r"\s+", " ", line)
    return line[:LINE_MAX]


def _key(text: str) -> str:
    m = _PR_REF.search(text) or re.search(r"#(\d+)\b", text)
    if m:
        return f"pr:{m.group(1)}"
    return "t:" + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()[:160]


def changelog_lines(body: str | None) -> list[tuple[str, str]]:
    """`(key, text)` per line of a release's notes: headings, contributor credits,
    the `Full Changelog` footer, images and HTML comments are left out."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    skipping = False
    body = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    for raw in body.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            skipping = bool(_SKIP_SECTIONS.search(stripped))
            continue
        if skipping or "full changelog" in stripped.lower() or stripped.startswith("!["):
            continue
        if "made their first contribution" in stripped:
            continue
        text = _clean(stripped)
        if not text or text in ("---", "***"):
            continue
        key = _key(text)
        if key in seen:
            continue
        seen.add(key)
        out.append((key, text))
        if len(out) >= LINES_PER_RELEASE:
            break
    return out


def _release(raw: dict) -> Release:
    return Release(
        tag=raw.get("tag_name") or "",
        name=(raw.get("name") or raw.get("tag_name") or "").strip(),
        url=raw.get("html_url") or "",
        published=raw.get("published_at") or raw.get("created_at"),
        prerelease=bool(raw.get("prerelease")),
        lines=changelog_lines(raw.get("body")),
    )


def selected(cfg: dict, releases: list[Release]) -> list[Release]:
    """The releases a repo's config keeps: prereleases only with `prereleases: true`, and
    only tags matching `match` when set."""
    match = re.compile(cfg["match"]) if cfg.get("match") else None
    return [
        r
        for r in releases
        if r.tag
        and (cfg.get("prereleases") or not r.prerelease)
        and (match is None or match.search(r.tag))
    ]


async def fetch_releases(repo: str, session: aiohttp.ClientSession) -> list[Release] | None:
    """The repo's latest published releases, oldest first, or None when GitHub can't be read.

    Anonymous by default (60 requests an hour per address); `GITHUB_TOKEN` raises the limit.
    Drafts are left out.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    url = API.format(repo=repo, n=PER_PAGE)
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(30)) as resp:
            if resp.status != 200:
                log.error(
                    "[%s] GitHub releases: HTTP %d",
                    repo,
                    resp.status,
                    extra={"transient": transient_status(resp.status)},
                )
                return None
            data = await resp.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        log.error("[%s] GitHub releases: %r", repo, exc)
        return None
    if not isinstance(data, list):
        log.error("[%s] GitHub releases: unexpected answer", repo)
        return None
    releases = [_release(r) for r in data if isinstance(r, dict) and not r.get("draft")]
    releases.sort(key=lambda r: r.published or "")
    return releases
