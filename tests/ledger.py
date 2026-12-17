# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""A pytest plugin (`-p tests.ledger`, in pyproject's addopts) recording what every test costs.

Each full run appends one JSON line to `test-runs.jsonl` and updates `test-times.json`, both gitignored,
at the main checkout's root whichever worktree ran it. `test-times.json` keeps every test's last time,
its mean over the runs that ran it, how many and when, so a test's cost sits next to the reason it is
kept (tests/AGENTS.md, "Cost"). A run picked with `-k`, a node id or `--lf` is recorded the same way:
it only touches the tests it ran. Prints nothing.
"""

import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

_start = 0.0
_ms: dict[str, float] = {}
_failed: list[str] = []


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


def pytest_sessionstart(session):
    global _start
    _start = time.monotonic()


def pytest_runtest_logreport(report):
    # setup + call + teardown: a slow fixture is the test's cost too
    _ms[report.nodeid] = _ms.get(report.nodeid, 0.0) + report.duration * 1000
    if report.failed and report.nodeid not in _failed:
        _failed.append(report.nodeid)


def pytest_sessionfinish(session, exitstatus):
    if not _ms:
        return
    try:
        main = Path(_git("rev-parse", "--path-format=absolute", "--git-common-dir")).parent
        at = datetime.now(UTC).isoformat(timespec="seconds")
        timed = {k: round(v) for k, v in _ms.items()}
        slowest = sorted(timed.items(), key=lambda kv: -kv[1])[:10]
        line = {
            "at": at,
            "commit": _git("rev-parse", "--short=8", "HEAD"),
            "run": len(timed),
            "failed": len(_failed),
            "failing": _failed,
            "ms": round((time.monotonic() - _start) * 1000),
            "slowest": slowest,
        }
        with (main / "test-runs.jsonl").open("a") as f:
            f.write(json.dumps(line) + "\n")

        path = main / "test-times.json"
        try:
            times = json.loads(path.read_text())
        except OSError, ValueError:
            times = {}
        for name, ms in timed.items():
            was = times.get(name, {})
            runs = was.get("runs", 0) + 1
            mean = round((was.get("mean", 0) * (runs - 1) + ms) / runs)
            times[name] = {"ms": ms, "mean": mean, "runs": runs, "at": at}
        # a test to a line, by name; written whole and renamed in, so a run in another worktree
        # never reads half a file
        rows = [f"{json.dumps(k)}: {json.dumps(times[k])}" for k in sorted(times)]
        tmp = path.with_name(f"{path.name}.{os.getpid()}")
        tmp.write_text("{\n" + ",\n".join(rows) + "\n}\n")
        tmp.replace(path)
    except Exception as e:  # never fail a run over its bookkeeping
        print(f"test ledger: this run was not recorded: {e}")
