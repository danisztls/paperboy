# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Telling an error that may pass on its own (a timeout, a dropped connection, a 5xx)
from one that needs a fix, for the ops report (`push/ops.py`).

An ERROR record is transient when the call site says so (`extra=TRANSIENT`, or
`extra={"transient": <bool>}` to decide either way), when an exception it carries
(`exc_info` or an argument) or that exception's cause is a network or server hiccup, or
when it comes from a library whose upstream is known to flake (yfinance). Anything else
needs a fix and is reported at once; a transient error is reported only once it persists.
"""

import logging

TRANSIENT = {"transient": True}

# Class names anywhere in an exception's MRO that mean "try again later", across
# aiohttp, httpx and the LLM SDKs, matched by name so no SDK has to be imported here.
_TRANSIENT_CLASSES = frozenset(
    {
        "TimeoutError",
        "ConnectionError",  # builtin: reset, refused, aborted
        "ClientConnectionError",  # aiohttp: DNS, connect, server disconnected
        "ClientPayloadError",
        "TransportError",  # httpx: ReadError, ConnectError, timeouts
        "APIConnectionError",  # anthropic / openai
        "APITimeoutError",
        "RateLimitError",
        "InternalServerError",
        "OverloadedError",
        "ServiceUnavailableError",
        "ServerError",  # google-genai: 5xx
        "DeadlineExceeded",
        "IncompleteReadError",
    }
)
_FLAKY_LIBRARIES = frozenset({"yfinance"})


def transient_status(status: int | None) -> bool:
    """An HTTP status worth retrying: timeouts, rate limits and server errors."""
    return isinstance(status, int) and (status in (408, 425, 429) or status >= 500)


def is_transient(exc: BaseException | None) -> bool:
    """Whether `exc`, or anything in its cause chain, is a network or server hiccup."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if any(c.__name__ in _TRANSIENT_CLASSES for c in type(exc).__mro__):
            return True
        status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
        if transient_status(status):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _exceptions(record: logging.LogRecord) -> list[BaseException]:
    found = [record.exc_info[1]] if record.exc_info and record.exc_info[1] else []
    args = record.args if isinstance(record.args, tuple) else ()
    return found + [a for a in args if isinstance(a, BaseException)]


def classify(record: logging.LogRecord) -> bool:
    """True when the ERROR `record` may pass on its own."""
    said = getattr(record, "transient", None)
    if isinstance(said, bool):
        return said
    if record.name.split(".")[0] in _FLAKY_LIBRARIES:
        return True
    return any(is_transient(exc) for exc in _exceptions(record))


def key(record: logging.LogRecord) -> str:
    """What failed, the same from one run to the next however it failed: the logger and
    the message with the exceptions it quotes left out (`extra={"ops_key": ...}` overrides).
    """
    if explicit := getattr(record, "ops_key", None):
        return str(explicit)
    args = record.args
    if isinstance(args, tuple) and args:
        args = tuple("…" if isinstance(a, BaseException) else a for a in args)
        try:
            text = str(record.msg) % args
        except TypeError, ValueError:
            text = record.getMessage()
    else:
        text = record.getMessage()
    return f"{record.name}: {text.splitlines()[0] if text else ''}"
