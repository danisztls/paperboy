# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Report a run's own errors to the inbox's ops channel (`inbox.ops_channel`).

`ErrorBuffer` is a logging handler that keeps every ERROR record logged while tasks
run, each with its full text and traceback and the lines logged since the error before it,
and whether it may pass on its own (`transient.classify`). `report_errors` posts the ones
that need a fix as one `level: error` message after the run, the first line of each error
in the body and the rest in its details (the inbox folds them away). A transient error is
held back until the same failure (`transient.key`) persists: seen in runs at least
`_PERSIST` apart and `_PERSIST_RUNS` times, never `_FORGET` apart; then it is reported,
with how long it has lasted, and again every `_REMIND` while it goes on. Those streaks live
in `<state_dir>/ops.json`. Nothing is sent when nothing needs reporting or no ops channel
is configured. The message is tagged `paperboy` in the group `project`, where releases put
a repo's name.
"""

import json
import logging
import pathlib
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import aiohttp

import transient
from pipeline import Detail
from push.inbox import InboxError, fit_details, post_envelope, server

log = logging.getLogger(__name__)

_MAX_LINES = 50
_LINE_LIMIT = 300
_CONTEXT_LINES = 20  # lines kept from before each error
_FORMATTER = logging.Formatter()

_PERSIST = timedelta(hours=6)  # a transient failure lasting this long ...
_PERSIST_RUNS = 3  # ... over at least this many runs needs a fix
_FORGET = timedelta(hours=36)  # one not seen for this long starts over (covers daily feeds)
_REMIND = timedelta(hours=24)  # a persisting failure is reported again this often
_OPS_FILE = "ops.json"


@dataclass
class Error:
    line: str  # the first line, for the body
    full: str  # the whole text and traceback
    context: list[str]  # the lines logged before it
    transient: bool
    key: str


class ErrorBuffer(logging.Handler):
    """Collects ERROR records with what led to them; install on the root logger for the task run.

    It sees every record that reaches the root's handlers (our loggers log DEBUG under
    systemd), keeping the last `_CONTEXT_LINES` of them; an error takes those with it and
    starts the count again, so no line is reported twice.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.errors: list[Error] = []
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
        message = record.getMessage()
        full = f"{record.name}: {message}"
        if record.exc_info:
            full += "\n" + _FORMATTER.formatException(record.exc_info)
        if record.stack_info:
            full += "\n" + record.stack_info
        self.errors.append(
            Error(
                line=f"{record.name}: {message.splitlines()[0] if message else ''}"[:_LINE_LIMIT],
                full=full,
                context=list(self._recent),
                transient=transient.classify(record),
                key=transient.key(record),
            )
        )
        self._recent.clear()


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _since(when: datetime) -> str:
    return when.astimezone().strftime("%a %d %b %H:%M")


def triage(errors: list[Error], streaks: dict, now: datetime) -> list[Error]:
    """The errors to report: every one that needs a fix, and the transient ones whose
    failure persists (their line then says since when). Updates `streaks` (a transient
    failure's key → `first`, `last`, `runs`, `reported`) in place and drops the stale ones.
    """
    stamp = now.isoformat(timespec="seconds")
    for key in list(streaks):
        last = _parse(streaks[key].get("last"))
        if last is None or now - last > _FORGET:
            del streaks[key]
    report: list[Error] = []
    counted: set[str] = set()
    for error in errors:
        if not error.transient:
            report.append(error)
            continue
        streak = streaks.setdefault(error.key, {"first": stamp, "runs": 0, "reported": None})
        if error.key not in counted:
            counted.add(error.key)
            streak["runs"] += 1
            streak["last"] = stamp
        first = _parse(streak["first"]) or now
        if streak["runs"] < _PERSIST_RUNS or now - first < _PERSIST:
            continue
        reported = _parse(streak.get("reported"))  # this run's counts: the same failure again
        if reported is not None and reported != now and now - reported < _REMIND:
            continue
        streak["reported"] = stamp
        error.line = f"{error.line} (failing since {_since(first)}, {streak['runs']} runs)"
        report.append(error)
    return report


def _details(errors: list[Error], log_path: pathlib.Path | None) -> list[dict] | None:
    """Each error in full, then the lines before each, then where the run's log is."""
    full = "\n\n".join(e.full for e in errors)
    before = "\n\n".join(
        "\n".join([f"Before {e.line}:", *(e.context or ["(nothing logged)"])]) for e in errors
    )
    return fit_details(
        [
            Detail("Errors in full", full),
            Detail("Logged before each", before),
            Detail("Run log", str(log_path) if log_path else ""),
        ]
    )


def _envelope(errors: list[Error], run_label: str, log_path: pathlib.Path | None = None) -> dict:
    shown, dropped = errors[:_MAX_LINES], len(errors) - _MAX_LINES
    body = "\n".join(f"- {e.line}" for e in shown)
    if dropped > 0:
        body += f"\n- … and {dropped} more (see the run log)"
    count = len(errors)
    envelope = {
        "title": f"paperboy: {count} error{'s' if count != 1 else ''} · {run_label}",
        "body": body,
        "source": "paperboy",
        "level": "error",
        "tags": {"project": ["paperboy"]},
        "details": _details(shown, log_path),
    }
    return {k: v for k, v in envelope.items() if v is not None}


def _load_streaks(path: pathlib.Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError, ValueError:
        return {}
    streaks = data.get("transient") if isinstance(data, dict) else None
    return streaks if isinstance(streaks, dict) else {}


def _save_streaks(path: pathlib.Path, streaks: dict) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"transient": streaks}, indent=2, ensure_ascii=False))
        tmp.replace(path)
    except OSError as exc:
        log.warning("Could not save %s: %s", path, exc)


async def report_errors(
    session: aiohttp.ClientSession,
    config: dict,
    buffer: ErrorBuffer,
    run_label: str,
    log_path: pathlib.Path | None = None,
    state_dir: pathlib.Path | None = None,
    now: datetime | None = None,
) -> None:
    """Post the errors that need a fix to the ops channel, naming the run's `log_path` in the
    details. Transient ones wait in `<state_dir>/ops.json` until they persist (`triage`);
    without a `state_dir` every error is reported. Failures here are only logged."""
    global_inbox = config.get("inbox") or {}
    channel = global_inbox.get("ops_channel")
    if not channel:
        return
    errors = buffer.errors
    if state_dir is not None:
        path = state_dir / _OPS_FILE
        streaks = _load_streaks(path)
        errors = triage(errors, streaks, now or datetime.now(UTC).replace(microsecond=0))
        _save_streaks(path, streaks)
        held = len(buffer.errors) - len(errors)
        if held:
            log.info("Held back %d transient error(s) until they persist", held)
    if not errors:
        return
    url, token = server(global_inbox)
    if not url or not token:
        log.warning("inbox.ops_channel is set but no inbox url/token is configured")
        return
    try:
        await post_envelope(session, url, token, channel, _envelope(errors, run_label, log_path))
    except (InboxError, aiohttp.ClientError, TimeoutError) as exc:
        log.warning("Could not report errors to the inbox: %s", exc)
