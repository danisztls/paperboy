# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Macro report: a country's policy rate, inflation and the market's expectations, as numbers.

`br`: the Selic target set at each COPOM meeting (BCB's site API), the 12-month IPCA
(IBGE's SIDRA) and the Focus survey's medians for IPCA, Selic, the exchange rate and GDP
(BCB's Olinda), with each median's change over the week. All open, no key.

`us`: FRED (St. Louis Fed's API, key in the global `fred.api_key` or $FRED_API_KEY): the fed
funds target range and its last move, 12-month CPI and core PCE, the FOMC's projection
medians (fed funds, PCE inflation, GDP, unemployment), the 5-year breakeven inflation rate
and the 10-year Treasury yield with their weekly change.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from urllib.parse import quote

import aiohttp

from transient import is_transient, transient_status

log = logging.getLogger(__name__)

_COPOM_URL = "https://www.bcb.gov.br/api/servico/sitebcb/historicotaxasjuros"
# Table 1737, variable 2265: IPCA accumulated over 12 months, last month published.
_IPCA_URL = "https://apisidra.ibge.gov.br/values/t/1737/n1/all/v/2265/p/last%201"
_FOCUS_URL = (
    "https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/"
    "ExpectativasMercadoAnuais"
)
# Focus indicator → (label, unit prefix, unit suffix), in report order.
_FOCUS = {
    "IPCA": ("IPCA", "", "%"),
    "Selic": ("Selic", "", "%"),
    "Câmbio": ("USD/BRL", "R$ ", ""),
    "PIB Total": ("GDP", "", "%"),
}
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


async def _get_json(
    session: aiohttp.ClientSession, url: str, label: str, *, secret: str | None = None
):
    """GET JSON; logs and returns None on failure. `secret` (a key in the URL) is
    redacted from the logged error, which can quote the URL and reaches the ops inbox."""
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                log.error(
                    "[macro] %s returned HTTP %s",
                    label,
                    resp.status,
                    extra={"transient": transient_status(resp.status)},
                )
                return None
            return await resp.json(content_type=None)
    except Exception as exc:
        text = str(exc).replace(secret, "***") if secret else str(exc)
        log.error("[macro] %s failed: %s", label, text, extra={"transient": is_transient(exc)})
        return None


def _odata(base: str, **params: str) -> str:
    """An OData URL: Olinda refuses `$filter` with spaces encoded as `+`."""
    return base + "?" + "&".join(f"%24{k}={quote(v, safe='')}" for k, v in params.items())


def _short_date(d: date) -> str:
    return f"{_MONTHS[d.month - 1]} {d.day}"


def _num(v: float, prefix: str = "", suffix: str = "") -> str:
    return f"{prefix}{v:,.2f}{suffix}"


def _delta(v: float) -> str:
    sign = "+" if v > 0 else "−"
    return f"{sign}{abs(v):.2f}"


def _selic(data) -> str | None:
    """`**target**: 13.75% (COPOM Dec 9, held)`."""
    meetings = sorted(
        (m for m in (data or {}).get("conteudo") or [] if m.get("MetaSelic") is not None),
        key=lambda m: m.get("DataReuniaoCopom") or "",
        reverse=True,
    )
    if not meetings:
        return None
    last = meetings[0]
    rate = float(last["MetaSelic"])
    when = datetime.fromisoformat(last["DataReuniaoCopom"].replace("Z", "+00:00"))
    change = "held"
    if len(meetings) > 1:
        diff = rate - float(meetings[1]["MetaSelic"])
        if abs(diff) >= 0.005:
            change = _delta(diff)
    return f"**target**: {_num(rate, suffix='%')} (COPOM {_short_date(when.date())}, {change})"


def _ipca(data) -> str | None:
    """`**12m**: 4.82% (Nov 2026)`. SIDRA's first row is the header."""
    rows = data if isinstance(data, list) else []
    if len(rows) < 2:
        return None
    row = rows[1]
    try:
        value = float(row["V"])
        period = row["D3C"]  # YYYYMM
        month = f"{_MONTHS[int(period[4:]) - 1]} {period[:4]}"
    except KeyError, ValueError, IndexError:
        return None
    return f"**12m**: {_num(value, suffix='%')} ({month})"


def _focus(data, years: list[str]) -> dict[str, str]:
    """Per indicator, `2026 5.20% · 2027 5.32% (+0.02)`: the latest median per year, with
    its change since the survey a week before (shown only when it moved)."""
    rows = (data or {}).get("value") or []
    by_key: dict[tuple[str, str], dict[str, float]] = {}
    for r in rows:
        if r.get("Mediana") is None:
            continue
        by_key.setdefault((r["Indicador"], r["DataReferencia"]), {})[r["Data"]] = float(
            r["Mediana"]
        )
    out: dict[str, str] = {}
    for indicator, (_label, prefix, suffix) in _FOCUS.items():
        parts = []
        for year in years:
            series = by_key.get((indicator, year))
            if not series:
                continue
            latest = max(series)
            text = f"{year} {_num(series[latest], prefix, suffix)}"
            week_ago = (date.fromisoformat(latest) - timedelta(days=7)).isoformat()
            earlier = [d for d in series if d <= week_ago]
            if earlier:
                diff = series[latest] - series[max(earlier)]
                if abs(diff) >= 0.005:
                    text += f" ({_delta(diff)})"
            parts.append(text)
        if parts:
            out[indicator] = "**Focus**: " + " · ".join(parts)
    return out


async def pull_br(session: aiohttp.ClientSession, today: date, keys: dict) -> str | None:
    """The Brazil report's body, or None when every source failed."""
    years = [str(today.year), str(today.year + 1)]
    indicators = " or ".join(f"Indicador eq '{i}'" for i in _FOCUS)
    since = (today - timedelta(days=21)).isoformat()
    focus_url = _odata(
        _FOCUS_URL,
        filter=f"({indicators}) and baseCalculo eq 0 and Data ge '{since}'",
        select="Indicador,Data,DataReferencia,Mediana",
        format="json",
    )
    copom, ipca, focus = await asyncio.gather(
        _get_json(session, _COPOM_URL, "COPOM history"),
        _get_json(session, _IPCA_URL, "IPCA (SIDRA)"),
        _get_json(session, focus_url, "Focus (Olinda)"),
    )
    selic_line, ipca_line, focus_lines = _selic(copom), _ipca(ipca), _focus(focus, years)
    if not (selic_line or ipca_line or focus_lines):
        return None

    lines: list[str] = []
    for indicator, (label, _p, _s) in _FOCUS.items():
        parts = [
            p
            for p in (
                selic_line if indicator == "Selic" else None,
                ipca_line if indicator == "IPCA" else None,
                focus_lines.get(indicator),
            )
            if p
        ]
        if parts:
            lines += [f"### {label}", " | ".join(parts)]
    return "\n".join(lines)


_FRED_URL = "https://api.stlouisfed.org/fred/series/observations"


def _fred_values(data) -> list[tuple[str, float]]:
    """FRED observations as (date, value), oldest first; "." (no value) skipped."""
    out = []
    for o in (data or {}).get("observations") or []:
        try:
            out.append((o["date"], float(o["value"])))
        except KeyError, ValueError:
            continue
    return out


def _weekly(obs: list[tuple[str, float]], label: str) -> str | None:
    """`**label**: 2.09% (−0.05)`: the latest value and its change over the week."""
    if not obs:
        return None
    day, value = obs[-1]
    text = f"**{label}**: {_num(value, suffix='%')}"
    week_ago = (date.fromisoformat(day) - timedelta(days=7)).isoformat()
    earlier = [v for d, v in obs if d <= week_ago]
    if earlier and abs(value - earlier[-1]) >= 0.005:
        text += f" ({_delta(value - earlier[-1])})"
    return text


def _monthly(obs: list[tuple[str, float]], label: str) -> str | None:
    """`**label**: 2.90% (Nov 2026)`: the latest month's value."""
    if not obs:
        return None
    day, value = obs[-1]
    month = f"{_MONTHS[int(day[5:7]) - 1]} {day[:4]}"
    return f"**{label}**: {_num(value, suffix='%')} ({month})"


def _projection(obs: list[tuple[str, float]], years: list[str], label: str) -> str | None:
    """`**FOMC median**: 2026 4.40% · 2027 3.90%` for the years asked."""
    by_year = {d[:4]: v for d, v in obs}
    parts = [f"{y} {_num(by_year[y], suffix='%')}" for y in years if y in by_year]
    return f"**{label}**: " + " · ".join(parts) if parts else None


def _fed_target(upper: list[tuple[str, float]], lower: list[tuple[str, float]]) -> str | None:
    """`**target**: 4.00–4.25% (last move Oct 29, −0.25)`."""
    if not upper or not lower:
        return None
    text = f"**target**: {lower[-1][1]:.2f}–{_num(upper[-1][1], suffix='%')}"
    current = upper[-1][1]
    for (_d, before), (day, after) in zip(reversed(upper[:-1]), reversed(upper)):
        if before != current:
            moved = date.fromisoformat(day)
            text += f" (last move {_short_date(moved)}, {_delta(current - before)})"
            break
    return text


async def pull_us(session: aiohttp.ClientSession, today: date, keys: dict) -> str | None:
    """The United States report's body, or None without a key or when every series failed."""
    api_key = keys.get("fred")
    if not api_key:
        log.error("[macro] us needs a FRED key: the global fred.api_key, or $FRED_API_KEY")
        return None
    years = [str(today.year), str(today.year + 1)]
    recent = (today - timedelta(days=21)).isoformat()
    # series id → (observation_start, units): pc1 is FRED's change from a year earlier.
    series = {
        "DFEDTARU": ((today - timedelta(days=400)).isoformat(), "lin"),
        "DFEDTARL": (recent, "lin"),
        "CPIAUCSL": ((today - timedelta(days=150)).isoformat(), "pc1"),
        "PCEPILFE": ((today - timedelta(days=150)).isoformat(), "pc1"),
        "FEDTARMD": (f"{years[0]}-01-01", "lin"),
        "PCECTPIMD": (f"{years[0]}-01-01", "lin"),
        "GDPC1MD": (f"{years[0]}-01-01", "lin"),
        "UNRATEMD": (f"{years[0]}-01-01", "lin"),
        "T5YIE": (recent, "lin"),
        "DGS10": (recent, "lin"),
    }

    async def fetch(sid: str, start: str, units: str):
        params = {
            "series_id": sid,
            "api_key": api_key,
            "file_type": "json",
            "observation_start": start,
            "units": units,
        }
        url = _FRED_URL + "?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())
        return sid, _fred_values(await _get_json(session, url, f"FRED {sid}", secret=api_key))

    obs = dict(await asyncio.gather(*(fetch(sid, *args) for sid, args in series.items())))

    sections = {
        "Fed funds": [
            _fed_target(obs["DFEDTARU"], obs["DFEDTARL"]),
            _projection(obs["FEDTARMD"], years, "FOMC median"),
        ],
        "Inflation": [
            _monthly(obs["CPIAUCSL"], "CPI 12m"),
            _monthly(obs["PCEPILFE"], "core PCE 12m"),
            _projection(obs["PCECTPIMD"], years, "FOMC median PCE"),
        ],
        "Treasuries": [
            _weekly(obs["T5YIE"], "5y breakeven"),
            _weekly(obs["DGS10"], "10y yield"),
        ],
        "GDP": [_projection(obs["GDPC1MD"], years, "FOMC median")],
        "Unemployment": [_projection(obs["UNRATEMD"], years, "FOMC median")],
    }
    lines: list[str] = []
    for label, parts in sections.items():
        if present := [p for p in parts if p]:
            lines += [f"### {label}", " | ".join(present)]
    return "\n".join(lines) or None


REGIONS = {"br": pull_br, "us": pull_us}
