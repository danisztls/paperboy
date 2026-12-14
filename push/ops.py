# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Report a run's own errors to the inbox's ops channel (`inbox.ops_channel`).

`ErrorBuffer` is a logging handler that keeps every ERROR record logged while tasks
run; `report_errors` posts them as one `level: error` message after the run. Nothing
is sent when the run logged no errors or no ops channel is configured. The message is
tagged `paperboy` in the group `project`, where releases put a repo's name.
"""

import logging

import aiohttp

from push.inbox import InboxError, post_envelope, server

log = logging.getLogger(__name__)

_MAX_LINES = 50
_LINE_LIMIT = 300


class ErrorBuffer(logging.Handler):
    """Collects formatted ERROR records; install on the root logger for the task run."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.lines: list[str] = []
        self.dropped = 0

    def emit(self, record: logging.LogRecord) -> None:
        if len(self.lines) >= _MAX_LINES:
            self.dropped += 1
            return
        text = record.getMessage().splitlines()[0] if record.getMessage() else ""
        self.lines.append(f"{record.name}: {text}"[:_LINE_LIMIT])


def _envelope(buffer: ErrorBuffer, run_label: str) -> dict:
    count = len(buffer.lines) + buffer.dropped
    body = "\n".join(f"- {line}" for line in buffer.lines)
    if buffer.dropped:
        body += f"\n- … and {buffer.dropped} more (see the run log)"
    return {
        "title": f"paperboy: {count} error{'s' if count != 1 else ''} · {run_label}",
        "body": body,
        "source": "paperboy",
        "level": "error",
        "tags": {"project": ["paperboy"]},
    }


async def report_errors(
    session: aiohttp.ClientSession, config: dict, buffer: ErrorBuffer, run_label: str
) -> None:
    """Post the buffered errors to the ops channel. Failures here are only logged."""
    global_inbox = config.get("inbox") or {}
    channel = global_inbox.get("ops_channel")
    if not channel or not (buffer.lines or buffer.dropped):
        return
    url, token = server(global_inbox)
    if not url or not token:
        log.warning("inbox.ops_channel is set but no inbox url/token is configured")
        return
    try:
        await post_envelope(session, url, token, channel, _envelope(buffer, run_label))
    except (InboxError, aiohttp.ClientError, TimeoutError) as exc:
        log.warning("Could not report errors to the inbox: %s", exc)
