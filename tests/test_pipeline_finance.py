# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""E2E tests for the finance pipeline (yfinance → DiscordText).

yfinance is sync and doesn't go through aiohttp, so we monkeypatch the two
module-level fetcher functions (`_fetch_quote_with_history`, `_fetch_quote_fast`)
instead of using aioresponses.
"""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp
import pytest

import pull.finance as finance
from pull.finance import Quote, _infer_exchange, _is_market_open
from tasks import process_finance_task
from tests.conftest import WEBHOOK_URL, make_ctx


def _quote(ticker, price, *, week_ago=None, low=None, high=None, unit="$", day_open=None):
    return Quote(
        ticker=ticker,
        price=price,
        week_ago_price=week_ago,
        year_low=low,
        year_high=high,
        unit=unit,
        day_open=day_open,
    )


def _patch_history(monkeypatch, quotes_by_ticker):
    monkeypatch.setattr(finance, "_fetch_quote_with_history", lambda t: quotes_by_ticker.get(t))


def _patch_fast(monkeypatch, quotes_by_ticker):
    monkeypatch.setattr(finance, "_fetch_quote_fast", lambda t: quotes_by_ticker.get(t))


@pytest.fixture
def market_open(monkeypatch):
    """Force monitor's market-state gate open so existing tests don't depend on wall clock."""
    monkeypatch.setattr(finance, "_is_market_open", lambda exchange, now_utc: True)


def _report_cfg(name="test-finance-report", stocks=None):
    return {
        "name": name,
        "pull": [{"finance": {"report": {"stocks": stocks or ["AAPL"]}}}],
        "push": [{"discord": {"webhook": WEBHOOK_URL, "wrap": False}}],
    }


def _monitor_cfg(name="test-finance-monitor", rules=None):
    return {
        "name": name,
        "pull": [{"finance": {"monitor": rules or []}}],
        "push": [{"discord": {"webhook": WEBHOOK_URL, "wrap": False}}],
    }


def _get_posted_body(mock_http) -> str:
    from yarl import URL

    calls = mock_http.requests.get(("POST", URL(WEBHOOK_URL)), [])
    assert calls, "No POST was made to the webhook"
    return json.loads(calls[0].kwargs["data"])["content"]


async def test_report_happy_path(monkeypatch, mock_http):
    _patch_history(
        monkeypatch,
        {
            "AAPL": _quote("AAPL", 220.50, week_ago=218.0, low=165.0, high=240.0),
            "MSFT": _quote("MSFT", 440.20, week_ago=436.7, low=370.0, high=470.0),
        },
    )
    mock_http.post(WEBHOOK_URL, status=204)

    cfg = _report_cfg(stocks=["AAPL", "MSFT"])
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(cfg, {}, make_ctx(session))

    assert "test-finance-report" in result
    assert result["test-finance-report"]["last_run"]
    assert "tickers" not in result["test-finance-report"]  # report stores no per-ticker state

    body = _get_posted_body(mock_http)
    assert body.startswith("​\n")
    assert "## 📊 " in body  # the title (emoji + date) as the Discord heading
    assert "Report" not in body  # literal "Report" removed
    assert "### AAPL" in body and "**now**: $220.50" in body
    assert "### MSFT" in body and "**now**: $440.20" in body
    assert " | " in body
    assert "**52w**: $165.00 (−25%)" in body and "$240.00 (+9%)" in body
    assert "_(" not in body  # deltas no longer italicized
    assert "```" not in body  # not code-block-wrapped
    # Week-change: AAPL = (220.5-218)/218 ≈ +1.1%
    assert "**week**: +1.1%" in body
    # No blank line between H3 and data line, nor between tickers
    assert "\n\n###" not in body


async def test_report_missing_data_renders_dash(monkeypatch, mock_http):
    _patch_history(
        monkeypatch,
        {
            "AAPL": _quote("AAPL", 220.50, week_ago=218.0, low=165.0, high=240.0),
            "BROKEN": None,  # simulated fetch failure
        },
    )
    mock_http.post(WEBHOOK_URL, status=204)

    cfg = _report_cfg(stocks=["AAPL", "BROKEN"])
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(cfg, {}, make_ctx(session))

    assert "test-finance-report" in result
    body = _get_posted_body(mock_http)
    assert "BROKEN" in body
    assert "—" in body  # em-dash for missing values


async def test_report_all_fetches_failed_no_post(monkeypatch, mock_http):
    _patch_history(monkeypatch, {"AAPL": None, "MSFT": None})
    mock_http.post(WEBHOOK_URL, status=204)

    cfg = _report_cfg(stocks=["AAPL", "MSFT"])
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(cfg, {}, make_ctx(session))

    assert result == {}
    posts = [c for c in mock_http.requests if c[0] == "POST"]
    assert len(posts) == 0


async def test_monitor_first_run_silent_records_baseline(monkeypatch, mock_http, market_open):
    _patch_fast(
        monkeypatch,
        {
            "AAPL": _quote("AAPL", 220.50),
            "NVDA": _quote("NVDA", 900.00),
        },
    )

    cfg = _monitor_cfg(
        rules=[
            {"ticker": "AAPL", "delta": 0.05},
            {"ticker": "NVDA", "delta": 0.05, "price": [800.0, 950.0]},
        ]
    )
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(cfg, {}, make_ctx(session))

    # First run: no previous baseline → no alerts, state populated, no Discord post.
    posts = [c for c in mock_http.requests if c[0] == "POST"]
    assert len(posts) == 0

    out = result["test-finance-monitor"]
    assert out["tickers"]["AAPL"]["last_price"] == 220.50
    assert out["tickers"]["NVDA"]["last_price"] == 900.00
    assert out["tickers"]["NVDA"]["band_side"] == "in"
    assert "band_side" not in out["tickers"]["AAPL"]  # no band on AAPL rule


async def test_monitor_delta_fires_after_baseline(monkeypatch, mock_http, market_open):
    _patch_fast(monkeypatch, {"AAPL": _quote("AAPL", 208.50)})  # 5.4% drop from 220.50
    mock_http.post(WEBHOOK_URL, status=204)

    cfg = _monitor_cfg(rules=[{"ticker": "AAPL", "delta": 0.05}])
    state = {
        "tasks": {
            "test-finance-monitor": {
                "last_run": "2026-05-17T14:17:00+00:00",
                "tickers": {"AAPL": {"last_price": 220.50}},
            }
        }
    }
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(cfg, state, make_ctx(session))

    body = _get_posted_body(mock_http)
    assert "## AAPL ↓ 5.4%" in body  # the title (what fired) as the Discord heading
    assert "test-finance-monitor" not in body
    assert "### AAPL" in body
    assert "**now**: $208.50" in body
    assert "↓" in body and "5.4%" in body
    assert "```" not in body
    # State is updated to new baseline
    assert result["test-finance-monitor"]["tickers"]["AAPL"]["last_price"] == 208.50


async def test_monitor_delta_below_threshold_silent(monkeypatch, mock_http, market_open):
    _patch_fast(monkeypatch, {"AAPL": _quote("AAPL", 222.00)})  # 0.68% up — under 5%

    cfg = _monitor_cfg(rules=[{"ticker": "AAPL", "delta": 0.05}])
    state = {
        "tasks": {
            "test-finance-monitor": {
                "last_run": "2026-05-17T14:17:00+00:00",
                "tickers": {"AAPL": {"last_price": 220.50}},
            }
        }
    }
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(cfg, state, make_ctx(session))

    posts = [c for c in mock_http.requests if c[0] == "POST"]
    assert len(posts) == 0
    # Baseline still rolls forward
    assert result["test-finance-monitor"]["tickers"]["AAPL"]["last_price"] == 222.00


async def test_monitor_band_crossing_fires_once(monkeypatch, mock_http, market_open):
    """Crossing out of band fires; staying outside on subsequent ticks doesn't re-fire."""
    cfg = _monitor_cfg(rules=[{"ticker": "NVDA", "delta": 0.50, "price": [800.0, 950.0]}])

    # Tick 1: was in-band at 900, now above 950 — fires "crossed 950 (band high)"
    _patch_fast(monkeypatch, {"NVDA": _quote("NVDA", 955.20)})
    mock_http.post(WEBHOOK_URL, status=204, repeat=True)

    state = {
        "tasks": {
            "test-finance-monitor": {
                "last_run": "2026-05-17T14:17:00+00:00",
                "tickers": {"NVDA": {"last_price": 900.00, "band_side": "in"}},
            }
        }
    }
    async with aiohttp.ClientSession() as session:
        r1 = await process_finance_task(cfg, state, make_ctx(session))

    body1 = _get_posted_body(mock_http)
    assert "### NVDA" in body1
    assert "**now**: $955.20" in body1
    assert "**crossed**: $950.00 (band high)" in body1
    assert r1["test-finance-monitor"]["tickers"]["NVDA"]["band_side"] == "above"

    # Tick 2: still above 950 — must not re-fire
    _patch_fast(monkeypatch, {"NVDA": _quote("NVDA", 960.10)})
    state2 = {"tasks": {"test-finance-monitor": r1["test-finance-monitor"]}}
    async with aiohttp.ClientSession() as session:
        r2 = await process_finance_task(cfg, state2, make_ctx(session))

    # Only one POST happened total
    posts = [c for c in mock_http.requests if c[0] == "POST"]
    assert len(posts) == 1
    assert r2["test-finance-monitor"]["tickers"]["NVDA"]["band_side"] == "above"


# --- Market-state gating unit tests ---


@pytest.mark.parametrize(
    "ticker,expected",
    [
        ("AAPL", "us_equity"),
        ("^GSPC", "us_equity"),
        ("ITSA4.SA", "b3"),
        ("EURUSD=X", "fx"),
        ("DX-Y.NYB", "fx"),
        ("BTC-USD", "crypto"),
        ("ETH-EUR", "crypto"),
        ("ABC-XYZ", "us_equity"),  # unknown quote ccy → not crypto, falls through
    ],
)
def test_infer_exchange(ticker, expected):
    assert _infer_exchange(ticker) == expected


def _utc(year, month, day, hour, minute, tz):
    """Build a UTC datetime from a wall-clock time in the given tz."""
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(tz)).astimezone(ZoneInfo("UTC"))


@pytest.mark.parametrize(
    "exchange,when_local,tz,expected",
    [
        # us_equity: 09:30–16:00 ET, Mon–Fri
        ("us_equity", (2026, 5, 13, 10, 0), "America/New_York", True),  # Wed 10:00
        ("us_equity", (2026, 5, 13, 9, 29), "America/New_York", False),  # 1 min early
        ("us_equity", (2026, 5, 13, 16, 0), "America/New_York", False),  # exactly close
        ("us_equity", (2026, 5, 16, 12, 0), "America/New_York", False),  # Saturday
        # DST sanity — same wall-clock open in summer (EDT) and winter (EST)
        ("us_equity", (2026, 1, 14, 10, 0), "America/New_York", True),  # EST winter
        ("us_equity", (2026, 7, 15, 10, 0), "America/New_York", True),  # EDT summer
        # b3: 10:00–17:00 São Paulo, Mon–Fri
        ("b3", (2026, 5, 13, 11, 0), "America/Sao_Paulo", True),
        ("b3", (2026, 5, 13, 17, 0), "America/Sao_Paulo", False),
        ("b3", (2026, 5, 16, 11, 0), "America/Sao_Paulo", False),  # Saturday
        # fx: Sun 17:00 ET → Fri 17:00 ET
        ("fx", (2026, 5, 13, 3, 0), "America/New_York", True),  # Wed pre-dawn
        ("fx", (2026, 5, 15, 16, 59), "America/New_York", True),  # Fri 16:59 ET
        ("fx", (2026, 5, 15, 17, 0), "America/New_York", False),  # Fri close
        ("fx", (2026, 5, 16, 12, 0), "America/New_York", False),  # Saturday
        ("fx", (2026, 5, 17, 16, 0), "America/New_York", False),  # Sun pre-open
        ("fx", (2026, 5, 17, 17, 0), "America/New_York", True),  # Sun open
        # crypto: always
        ("crypto", (2026, 5, 16, 3, 0), "America/New_York", True),  # Sat 3am
    ],
)
def test_is_market_open(exchange, when_local, tz, expected):
    assert _is_market_open(exchange, _utc(*when_local, tz)) is expected


async def test_monitor_skips_closed_market(monkeypatch, mock_http):
    """Closed-market rules skip fetch + alerts entirely; their state is preserved."""
    fetch_calls: list[str] = []

    def _fake_fast(t):
        fetch_calls.append(t)
        return _quote(t, 100.00)

    monkeypatch.setattr(finance, "_fetch_quote_fast", _fake_fast)
    # Freeze the clock to a Saturday — us_equity closed, crypto open.
    saturday = _utc(2026, 5, 16, 12, 0, "America/New_York")
    monkeypatch.setattr(finance, "_now_utc", lambda: saturday)
    mock_http.post(WEBHOOK_URL, status=204)  # BTC-USD's move fires an alert

    cfg = _monitor_cfg(
        rules=[
            {"ticker": "AAPL", "delta": 0.0001},  # inferred us_equity → skipped
            {"ticker": "BTC-USD", "delta": 0.0001},  # inferred crypto → fetched
        ]
    )
    state = {
        "tasks": {
            "test-finance-monitor": {
                "last_run": "2026-05-15T19:00:00+00:00",
                "tickers": {
                    "AAPL": {"last_price": 220.50},
                    "BTC-USD": {"last_price": 50000.00},
                },
            }
        }
    }
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(cfg, state, make_ctx(session))

    # Only BTC-USD was fetched; AAPL skipped entirely.
    assert fetch_calls == ["BTC-USD"]
    # AAPL state preserved verbatim; BTC-USD rolled forward to new price.
    out = result["test-finance-monitor"]
    assert out["tickers"]["AAPL"] == {"last_price": 220.50}
    assert out["tickers"]["BTC-USD"]["last_price"] == 100.00


async def test_monitor_inbox_message_names_the_alerts_and_a_band_exit_is_louder(
    monkeypatch, mock_http, market_open
):
    from yarl import URL

    channel = "https://inbox.example/finance"
    _patch_fast(monkeypatch, {"AAPL": _quote("AAPL", 208.50), "NVDA": _quote("NVDA", 955.20)})
    mock_http.post(channel, status=200, payload={"id": "a"})
    cfg = {
        **_monitor_cfg(
            rules=[
                {"ticker": "AAPL", "delta": 0.05},
                {"ticker": "NVDA", "delta": 0.50, "price": [800.0, 950.0]},
            ]
        ),
        "push": [
            {
                "inbox": {
                    "channel": "finance",
                    "url": "https://inbox.example",
                    "token": "inb_test",
                    "priority": 4,
                }
            }
        ],
    }
    state = {
        "tasks": {
            "test-finance-monitor": {
                "last_run": "2026-05-17T14:17:00+00:00",
                "tickers": {
                    "AAPL": {"last_price": 220.50},
                    "NVDA": {"last_price": 900.00, "band_side": "in"},
                },
            }
        }
    }
    async with aiohttp.ClientSession() as session:
        await process_finance_task(cfg, state, make_ctx(session))

    envelope = mock_http.requests[("POST", URL(channel))][0].kwargs["json"]
    assert envelope["title"] == "AAPL ↓ 5.4% · NVDA $950.00 (band high)"
    assert envelope["priority"] == 5
    # AAPL fell and NVDA rose out of its band.
    assert envelope["level"] == {"name": "out of band", "tone": "warning", "icon": "arrow-up-down"}
    assert envelope["tags"] == {"task": ["test-finance-monitor"], "ticker": ["AAPL", "NVDA"]}
    assert envelope["source"] == "test-finance-monitor"  # no pretty_name: the header is the name
    assert "meta" not in envelope  # the body already carries each price
    assert envelope["body"].startswith("### AAPL")  # the title is the heading, not repeated


def test_monitor_level_says_what_happened_and_which_way():
    from pull.finance import Alert, _monitor_level

    def alert(rising, label="15min", band_exit=False):
        return Alert("X", 1.0, label, "v", band_exit=band_exit, rising=rising)

    assert _monitor_level([alert(True), alert(True, "today")]) == {
        "name": "move",
        "icon": "trending-up",
    }
    assert _monitor_level([alert(False, "crossed")]) == {
        "name": "back in band",
        "icon": "trending-down",
    }
    assert _monitor_level([alert(False, "crossed"), alert(True)]) == {
        "name": "move",
        "icon": "arrow-up-down",
    }
    assert _monitor_level([alert(False, "crossed", band_exit=True)]) == {
        "name": "out of band",
        "tone": "warning",
        "icon": "trending-down",
    }


async def test_report_prices_carry_their_own_currency(monkeypatch, mock_http):
    from yarl import URL

    channel = "https://inbox.example/finance"
    _patch_history(
        monkeypatch,
        {
            "USDBRL=X": _quote("USDBRL=X", 5.77, week_ago=5.70, low=4.88, high=6.0, unit="R$ "),
            "DX-Y.NYB": _quote("DX-Y.NYB", 105.75, unit=""),
        },
    )
    mock_http.post(channel, status=200, payload={"id": "a"})
    cfg = {
        **_report_cfg(stocks=["USDBRL=X", "DX-Y.NYB"]),
        "push": [{"inbox": {"channel": "finance", "url": "https://inbox.example", "token": "t"}}],
    }
    async with aiohttp.ClientSession() as session:
        await process_finance_task(cfg, {}, make_ctx(session))

    envelope = mock_http.requests[("POST", URL(channel))][0].kwargs["json"]
    assert envelope["title"].startswith("📊 ")
    assert "**now**: R$ 5.77" in envelope["body"] and "R$ 4.88 (−15%)" in envelope["body"]
    assert "**now**: 105.75" in envelope["body"]
    assert "meta" not in envelope


def test_unit_follows_the_currency_and_an_index_has_none():
    class T:
        def __init__(self, md):
            self.history_metadata = md

    assert finance._unit(T({"currency": "BRL", "instrumentType": "CURRENCY"})) == "R$ "
    assert finance._unit(T({"currency": "USD", "instrumentType": "INDEX"})) == ""
    assert finance._unit(T({"currency": "CHF"})) == "CHF "
    assert finance._unit(T({})) == "$"


async def test_monitor_post_failure_keeps_the_old_baseline(monkeypatch, mock_http, market_open):
    _patch_fast(monkeypatch, {"AAPL": _quote("AAPL", 208.50)})
    mock_http.post(WEBHOOK_URL, status=400)
    cfg = _monitor_cfg(rules=[{"ticker": "AAPL", "delta": 0.05}])
    state = {
        "tasks": {
            "test-finance-monitor": {
                "last_run": "2026-05-17T14:17:00+00:00",
                "tickers": {"AAPL": {"last_price": 220.50}},
            }
        }
    }
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(cfg, state, make_ctx(session))

    assert result == {}


def _macro_cfg(name="test-macro"):
    return {
        "name": name,
        "pull": [{"finance": {"macro": ["br"]}}],
        "push": [{"discord": {"webhook": WEBHOOK_URL, "wrap": False}}],
    }


def _mock_br(mock_http, *, focus_status=200):
    import re
    from datetime import date

    year = date.today().year
    mock_http.get(
        "https://www.bcb.gov.br/api/servico/sitebcb/historicotaxasjuros",
        payload={
            "conteudo": [
                {"DataReuniaoCopom": "2026-12-09T03:00:00Z", "MetaSelic": 13.25},
                {"DataReuniaoCopom": "2026-11-04T03:00:00Z", "MetaSelic": 13.75},
            ]
        },
    )
    mock_http.get(
        re.compile(r"https://apisidra\.ibge\.gov\.br/.*"),
        payload=[{"V": "Valor"}, {"V": "4.82", "D3C": "202611"}],
    )

    def row(ind, data, ref, med):
        return {"Indicador": ind, "Data": data, "DataReferencia": str(ref), "Mediana": med}

    mock_http.get(
        re.compile(r"https://olinda\.bcb\.gov\.br/.*"),
        status=focus_status,
        payload={
            "value": [
                row("IPCA", "2026-12-11", year, 5.20),
                row("IPCA", "2026-12-04", year, 5.18),
                row("IPCA", "2026-12-11", year + 1, 5.32),
                row("IPCA", "2026-12-04", year + 1, 5.32),
                row("Câmbio", "2026-12-11", year, 5.6),
            ]
        },
    )


async def test_macro_br_reports_policy_rate_inflation_and_focus(mock_http):
    from datetime import date

    year = date.today().year
    _mock_br(mock_http)
    mock_http.post(WEBHOOK_URL, status=204)
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(_macro_cfg(), {}, make_ctx(session))

    assert result["test-macro"]["last_run"]
    body = _get_posted_body(mock_http)
    assert "## 🏦 Brazil · " in body  # the title as Discord's heading
    assert "**target**: 13.25% (COPOM Dec 9, −0.50)" in body
    assert (
        f"**12m**: 4.82% (Nov 2026) | **Focus**: {year} 5.20% (+0.02) · {year + 1} 5.32%\n" in body
    )
    assert f"### USD/BRL\n**Focus**: {year} R$ 5.60" in body
    assert "GDP" not in body  # no data, no section


async def test_macro_keeps_what_answered_when_one_source_fails(mock_http):
    _mock_br(mock_http, focus_status=503)
    mock_http.post(WEBHOOK_URL, status=204)
    async with aiohttp.ClientSession() as session:
        await process_finance_task(_macro_cfg(), {}, make_ctx(session))

    body = _get_posted_body(mock_http)
    assert "**target**: 13.25%" in body and "**12m**: 4.82%" in body
    assert "Focus" not in body


def test_config_checks_the_macro_regions():
    from config import validate_config

    assert validate_config({"tasks": [_macro_cfg()]}) == []
    bad = _macro_cfg()
    bad["pull"] = [{"finance": {"macro": ["xx"]}}]
    assert validate_config({"tasks": [bad]})
    both = _macro_cfg()
    both["pull"] = [{"finance": {"macro": ["br"], "report": {"stocks": ["AAPL"]}}}]
    assert validate_config({"tasks": [both]})


def _mock_fred(mock_http, *, fail=()):
    import re
    from datetime import date

    year = date.today().year
    data = {
        "DFEDTARU": [("2026-10-28", "4.00"), ("2026-10-29", "4.25"), ("2026-12-14", "4.25")],
        "DFEDTARL": [("2026-12-14", "4.00")],
        "CPIAUCSL": [("2026-10-01", "3.1"), ("2026-11-01", "2.93478")],
        "PCEPILFE": [("2026-10-01", "2.8")],
        "FEDTARMD": [(f"{year}-01-01", "4.1"), (f"{year + 1}-01-01", "3.6")],
        "PCECTPIMD": [(f"{year}-01-01", "2.6")],
        "GDPC1MD": [],
        "UNRATEMD": [(f"{year}-01-01", ".")],
        "T5YIE": [("2026-12-04", "2.14"), ("2026-12-11", "2.09")],
        "DGS10": [("2026-12-04", "4.93"), ("2026-12-11", "4.93")],
    }

    def respond(url, **kwargs):
        from aioresponses import CallbackResult

        sid = url.query["series_id"]
        assert url.query["api_key"] == "k-123"
        assert url.query["units"] == ("pc1" if sid in ("CPIAUCSL", "PCEPILFE") else "lin")
        if sid in fail:
            return CallbackResult(status=500)
        obs = [{"date": d, "value": v} for d, v in data[sid]]
        return CallbackResult(payload={"observations": obs})

    mock_http.get(
        re.compile(r"https://api\.stlouisfed\.org/fred/series/observations.*"),
        callback=respond,
        repeat=True,
    )


async def test_macro_us_reads_fred_with_the_global_key(mock_http):
    from datetime import date

    year = date.today().year
    _mock_fred(mock_http, fail=("GDPC1MD",))
    mock_http.post(WEBHOOK_URL, status=204)
    cfg = _macro_cfg()
    cfg["pull"] = [{"finance": {"macro": ["us"]}}]
    async with aiohttp.ClientSession() as session:
        ctx = make_ctx(session)
        ctx.config["fred"] = {"api_key": "k-123"}
        await process_finance_task(cfg, {}, ctx)

    body = _get_posted_body(mock_http)
    assert "## 🏦 United States · " in body
    assert "**target**: 4.00–4.25% (last move Oct 29, +0.25)" in body
    assert f"**FOMC median**: {year} 4.10% · {year + 1} 3.60%" in body
    assert "**CPI 12m**: 2.93% (Nov 2026) | **core PCE 12m**: 2.80% (Oct 2026)" in body
    assert body.endswith("**5y breakeven**: 2.09% (−0.05) | **10y yield**: 4.93%")  # unmoved
    assert "GDP" not in body and "Unemployment" not in body  # failed and empty series


async def test_macro_us_without_a_key_posts_nothing(mock_http, monkeypatch, caplog):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    cfg = _macro_cfg()
    cfg["pull"] = [{"finance": {"macro": ["us"]}}]
    async with aiohttp.ClientSession() as session:
        result = await process_finance_task(cfg, {}, make_ctx(session))

    assert result == {}  # nothing pulled: retried next run
    assert "FRED key" in caplog.text


async def test_a_failed_request_never_logs_the_key(caplog):
    from pull import macro

    class Boom:
        def get(self, url, **kw):
            raise RuntimeError(f"cannot reach {url}")

    assert (
        await macro._get_json(Boom(), "https://x/?api_key=k-123", "FRED X", secret="k-123") is None
    )
    assert "k-123" not in caplog.text and "api_key=***" in caplog.text


async def test_day_delta_alerts_once_per_step_from_the_sessions_open(
    monkeypatch, mock_http, market_open
):
    """Open 10.00, step 5%: 10.50 alerts; holding or easing back doesn't; 11.00 (2×)
    does; a turn below the open does; a new session (another open) starts over."""
    cfg = _monitor_cfg(rules=[{"ticker": "ERII", "day_delta": 0.05}])
    mock_http.post(WEBHOOK_URL, status=204, repeat=True)
    state: dict = {"tasks": {}}
    posted: list[str] = []

    async def tick(price, day_open=10.0):
        _patch_fast(monkeypatch, {"ERII": _quote("ERII", price, day_open=day_open)})
        before = len(mock_http.requests.get(("POST", URL(WEBHOOK_URL)), []))
        async with aiohttp.ClientSession() as session:
            result = await process_finance_task(cfg, state, make_ctx(session))
        state["tasks"].update(result)
        calls = mock_http.requests.get(("POST", URL(WEBHOOK_URL)), [])
        posted.append(
            json.loads(calls[-1].kwargs["data"])["content"] if len(calls) > before else ""
        )

    from yarl import URL

    for price in (10.40, 10.50, 10.60, 10.20, 11.00, 9.50):
        await tick(price)
    await tick(10.60, day_open=10.10)  # next session: 4.95% from its open, under one step
    await tick(10.70, day_open=10.10)

    alerted = [bool(p) for p in posted]
    assert alerted == [False, True, False, False, True, True, False, True]
    assert "## ERII ↑ 5.0% today" in posted[1] and "**today**: ↑ 5.0%" in posted[1]
    assert "↑ 10.0% today" in posted[4] and "↓ 5.0% today" in posted[5]
    assert state["tasks"]["test-finance-monitor"]["tickers"]["ERII"]["day_steps"] == 1


def test_config_needs_something_to_watch_in_a_monitor_rule():
    from config import validate_config

    def cfg(rule):
        return {"tasks": [_monitor_cfg(rules=[rule])]}

    assert validate_config(cfg({"ticker": "ERII", "day_delta": 0.05})) == []
    assert validate_config(cfg({"ticker": "ERII", "price": [6.5, 8.0]})) == []
    assert validate_config(cfg({"ticker": "ERII"}))
    assert validate_config(cfg({"ticker": "ERII", "day_delta": 0}))
