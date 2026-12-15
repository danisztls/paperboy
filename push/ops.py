# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Report a run's own errors to the inbox's ops channel (`inbox.ops_channel`).

`ErrorBuffer` is a logging handler that keeps every ERROR record logged while tasks
run, each with its full text and traceback and the lines logged since the error before it;
`report_errors` posts them as one `level: error` message after the run, the first line of
each error in the body and the rest in its details (the inbox folds them away). Nothing
is sent when the run logged no errors or no ops channel is configured. The message is
tagged `paperboy` in the group `project`, where releases put a repo's name.
"""

import logging
import pathlib
from collections import deque
from datetime import datetime

import aiohttp

from pipeline import Detail
from push.inbox import InboxError, fit_details, post_envelope, server

log = logging.getLogger(__name__)

_MAX_LINES = 50
_LINE_LIMIT = 300
_CONTEXT_LINES = 20  # lines kept from before each error
_FORMATTER = logging.Formatter()


class ErrorBuffer(logging.Handler):
    """Collects ERROR records with what led to them; install on the root logger for the task run.

    It sees every record that reaches the root's handlers (our loggers log DEBUG under
    systemd), keeping the last `_CONTEXT_LINES` of them; an error takes those with it and
    starts the count again, so no line is reported twice.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.lines: list[str] = []  # each error's first line, for the body
        self.full: list[str] = []  # each error's whole text and traceback
        self.context: list[list[str]] = []  # the lines before each error
        self.dropped = 0
        self._recent: deque[str] = deque(maxlen=_CONTEXT_LINES)

    @staticmethod
    def _line(record: logging.LogRecord) -> str:
        first = (record.getMessage().splitlines() or [""])[0]
        when = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        return f"{when} {record.levelname} {record.name}: {first}"[:_LINE_LIMIT]

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.ERROR:
            self._recent.append(self._line(record))
            return
        if len(self.lines) >= _MAX_LINES:
            self.dropped += 1
            return
        message = record.getMessage()
        text = message.splitlines()[0] if message else ""
        self.lines.append(f"{record.name}: {text}"[:_LINE_LIMIT])
        full = f"{record.name}: {message}"
        if record.exc_info:
            full += "\n" + _FORMATTER.formatException(record.exc_info)
        if record.stack_info:
            full += "\n" + record.stack_info
        self.full.append(full)
        self.context.append(list(self._recent))
        self._recent.clear()


def _details(buffer: ErrorBuffer, log_path: pathlib.Path | None) -> list[dict] | None:
    """Each error in full, then the lines before each, then where the run's log is."""
    full = "\n\n".join(buffer.full)
    before = "\n\n".join(
        "\n".join([f"Before {line}:", *(lines or ["(nothing logged)"])])
        for line, lines in zip(buffer.lines, buffer.context, strict=True)
    )
    return fit_details(
        [
            Detail("Errors in full", full),
            Detail("Logged before each", before),
            Detail("Run log", str(log_path) if log_path else ""),
        ]
    )


def _envelope(buffer: ErrorBuffer, run_label: str, log_path: pathlib.Path | None = None) -> dict:
    count = len(buffer.lines) + buffer.dropped
    body = "\n".join(f"- {line}" for line in buffer.lines)
    if buffer.dropped:
        body += f"\n- … and {buffer.dropped} more (see the run log)"
    envelope = {
        "title": f"paperboy: {count} error{'s' if count != 1 else ''} · {run_label}",
        "body": body,
        "source": "paperboy",
        "level": "error",
        "tags": {"project": ["paperboy"]},
        "details": _details(buffer, log_path),
    }
    return {k: v for k, v in envelope.items() if v is not None}


async def report_errors(
    session: aiohttp.ClientSession,
    config: dict,
    buffer: ErrorBuffer,
    run_label: str,
    log_path: pathlib.Path | None = None,
) -> None:
    """Post the buffered errors to the ops channel, naming the run's `log_path` in the details.
    Failures here are only logged."""
    global_inbox = config.get("inbox") or {}
    channel = global_inbox.get("ops_channel")
    if not channel or not (buffer.lines or buffer.dropped):
        return
    url, token = server(global_inbox)
    if not url or not token:
        log.warning("inbox.ops_channel is set but no inbox url/token is configured")
        return
    try:
        await post_envelope(session, url, token, channel, _envelope(buffer, run_label, log_path))
    except (InboxError, aiohttp.ClientError, TimeoutError) as exc:
        log.warning("Could not report errors to the inbox: %s", exc)
