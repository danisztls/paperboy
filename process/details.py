# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Details: plain-text sections a message keeps for a closer look (why it was sent, how it was made).

Producers put them on `Item.meta["details"]` (and `MemoryParagraph.details`) as `Detail`s; a
target that can fold text away (the inbox) shows them, every other target ignores them.
"""

from pipeline import Detail


def _tokens(trace: dict) -> str | None:
    tin, tout = trace.get("input_tokens"), trace.get("output_tokens")
    if tin is None and tout is None:
        return None
    return f"{tin if tin is not None else '?'} in / {tout if tout is not None else '?'} out tokens"


def llm_line(trace: dict | None) -> str | None:
    """`model · tokens · latency` from an adapter's trace, or None without one."""
    if not trace:
        return None
    latency = trace.get("latency_s")
    parts = [
        trace.get("model_used"),
        _tokens(trace),
        f"{latency:.1f} s" if isinstance(latency, (int, float)) else None,
    ]
    return " · ".join(p for p in parts if p) or None


def additions_lines(additions: list | None, floor: int | None = None) -> list[str]:
    """The sentences written past the length floor, each with what it adds."""
    if not additions:
        return []
    head = f"Past the {floor}-character floor:" if floor else "Past the length floor:"
    lines = [head]
    for a in additions:
        sentence = a.get("sentence") if isinstance(a, dict) else getattr(a, "sentence", "")
        adds = a.get("adds") if isinstance(a, dict) else getattr(a, "adds", "")
        lines.append(f"- {sentence.strip()}\n  adds: {adds.strip()}")
    return lines


def summary_detail(
    trace: dict | None, source: str, floor: int | None = None, label: str = "Summary"
) -> Detail | None:
    """How a summary was made: what it was made from, the model's line, and its additions."""
    lines = [f"From {source}."]
    if line := llm_line(trace):
        lines.append(line)
    if extra := additions_lines((trace or {}).get("additions"), floor):
        lines += ["", *extra]
    return Detail(label, "\n".join(lines))


def with_details(meta: dict, *details: Detail | None) -> dict:
    """`meta` with `details` appended to its `details` list (a copy; `meta` is left alone)."""
    added = [d for d in details if d and d.text.strip()]
    if not added:
        return meta
    return {**meta, "details": [*(meta.get("details") or []), *added]}
