# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Macro report: a country's policy rate, inflation and the market's expectations, as numbers.

`br`: the Selic target set at each COPOM meeting (BCB's site API), the 12-month IPCA
(IBGE's SIDRA) and the Focus survey's medians for IPCA, Selic, the exchange rate and GDP
(BCB's Olinda), with each median's change over the week. All open, no key.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from urllib.parse import quote

import aiohttp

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


async def _get_json(session: aiohttp.ClientSession, url: str, label: str):
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                log.error("[macro] %s returned HTTP %s", label, resp.status)
                return None
            return await resp.json(content_type=None)
    except Exception as exc:
        log.error("[macro] %s failed: %s", label, exc)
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


async def pull_br(session: aiohttp.ClientSession, today: date) -> str | None:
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


REGIONS = {"br": pull_br}
