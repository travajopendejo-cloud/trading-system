"""The paper stock pot is a yardstick. It must not touch the crypto account."""

from datetime import date, datetime, timedelta, timezone

import pytest

from core.config import load_global_config
from core.dashboard import DASHBOARD_HTML
from core.orchestrator import Orchestrator
from core.risk import RiskManager
from core.state_store import StateStore
from core.stock_benchmark import (
    StockPot,
    is_trading_day,
    load_stock_config,
    parse_yahoo_chart,
    quote_is_for_session,
    session_open,
)
MONDAY_OPEN = datetime(2026, 12, 7, 14, 35, tzinfo=timezone.utc)  # 9:35 Eastern
SUNDAY = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
FRIDAY_CLOSE = int(datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc).timestamp())
MONDAY_PRINT = int(datetime(2026, 12, 7, 14, 35, tzinfo=timezone.utc).timestamp())
# Thursday 17 Dec 2026, 9:35 Eastern. The pot missed this open.
THURSDAY_OPEN = datetime(2026, 12, 17, 14, 35, tzinfo=timezone.utc)
THURSDAY_PRINT = int(THURSDAY_OPEN.timestamp())


def _quotes(as_of, price=100.0):
    def fetch(symbols):
        return {symbol: {"symbol": symbol, "price": price + index, "as_of": as_of} for index, symbol in enumerate(symbols)}

    return fetch


def _pot(store, fetch, budget=10_000):
    config = load_stock_config()
    return StockPot(budget, config["tickers"], lambda: store, fetch=fetch, buys=config["buys"])


def test_tickers_come_from_config_and_exclude_congress_funds():
    config = load_stock_config()
    symbols = [row["symbol"] for row in config["tickers"]]
    assert symbols == ["NBIS", "CRWV", "NVDA", "AMD", "GOOGL", "UBER"]
    assert "NANC" not in symbols and "KRUZ" not in symbols


def test_weekend_and_holiday_are_not_sessions():
    assert session_open(SUNDAY) is False
    assert is_trading_day(date(2027, 1, 1)) is False
    assert session_open(datetime(2027, 1, 4, 14, 35, tzinfo=timezone.utc)) is True
    assert quote_is_for_session(FRIDAY_CLOSE, MONDAY_OPEN) is False
    assert quote_is_for_session(MONDAY_PRINT, MONDAY_OPEN) is True


def test_yahoo_chart_parser_reads_the_regular_price():
    payload = {"chart": {"result": [{"meta": {"regularMarketPrice": 138.81, "regularMarketTime": MONDAY_PRINT}}]}}
    row = parse_yahoo_chart(payload, "nvda")
    assert row["symbol"] == "NVDA"
    assert row["price"] == pytest.approx(138.81)


def test_first_buy_is_an_equal_sixth_and_a_second_call_does_nothing():
    store = StateStore.local()
    calls = {"n": 0}

    def fetch(symbols):
        calls["n"] += 1
        return _quotes(MONDAY_PRINT, 100)(symbols)

    pot = _pot(store, fetch)
    made = pot.tick(MONDAY_OPEN)
    assert made["symbols"] == ["NBIS", "CRWV", "NVDA", "AMD", "GOOGL", "UBER"]
    each = round(10_000 / 12 / 6, 2)
    page = pot.status(MONDAY_OPEN)
    assert page["buys_done"] == 1
    assert [row["spent"] for row in pot.rows] == [each] * 6
    assert pot.tick(MONDAY_OPEN.replace(hour=16)) is None
    assert calls["n"] == 1
    assert len(pot.rows) == 6


def test_no_buy_on_a_weekend_or_a_stale_friday_print():
    store = StateStore.local()
    calls = {"n": 0}

    def fetch(symbols):
        calls["n"] += 1
        return _quotes(FRIDAY_CLOSE)(symbols)

    pot = _pot(store, fetch)
    assert pot.tick(SUNDAY) is None
    assert calls["n"] == 0
    assert pot.tick(MONDAY_OPEN) is None
    assert calls["n"] == 1
    assert pot.rows == []
    page = pot.status(SUNDAY)
    assert page["buys_done"] == 0
    assert "Monday" in page["next_buy"]
    assert "delayed" in page["delayed"].lower() or "may be delayed" in page["delayed"]


def test_a_weekday_open_buys_when_every_price_is_from_that_session():
    store = StateStore.local()
    pot = _pot(store, _quotes(THURSDAY_PRINT, 80))
    made = pot.tick(THURSDAY_OPEN)
    assert made["month"] == "2026-12"
    assert made["symbols"] == ["NBIS", "CRWV", "NVDA", "AMD", "GOOGL", "UBER"]
    assert pot.status(THURSDAY_OPEN)["buys_done"] == 1
    assert pot.tick(THURSDAY_OPEN + timedelta(minutes=5)) is None
    assert len(pot.rows) == 6


def test_a_partial_open_quote_is_retried_and_then_the_buy_runs():
    store = StateStore.local()
    calls = {"n": 0}

    def fetch(symbols):
        calls["n"] += 1
        if calls["n"] == 1:
            # The live book looked like this: a few names priced, the rest missing,
            # so the all-or-nothing check never passed and the next try waited hours.
            return {symbols[0]: {"symbol": symbols[0], "price": 100.0, "as_of": THURSDAY_PRINT}}
        return _quotes(THURSDAY_PRINT, 80)(symbols)

    pot = _pot(store, fetch)
    assert pot.tick(THURSDAY_OPEN) is None
    assert pot.rows == []
    assert "today's open" in pot.status(THURSDAY_OPEN)["next_buy"]
    assert "Monday" not in pot.status(THURSDAY_OPEN)["next_buy"]
    # Inside the short retry gap nothing is downloaded again.
    assert pot.tick(THURSDAY_OPEN + timedelta(seconds=30)) is None
    assert calls["n"] == 1
    made = pot.tick(THURSDAY_OPEN + timedelta(minutes=2))
    assert made["symbols"] == ["NBIS", "CRWV", "NVDA", "AMD", "GOOGL", "UBER"]
    assert calls["n"] == 2
    assert len(pot.rows) == 6


def test_a_previous_close_at_the_bell_does_not_count_as_the_open():
    store = StateStore.local()
    calls = {"n": 0}

    def fetch(symbols):
        calls["n"] += 1
        as_of = FRIDAY_CLOSE if calls["n"] == 1 else THURSDAY_PRINT
        return _quotes(as_of, 90)(symbols)

    pot = _pot(store, fetch)
    assert pot.tick(THURSDAY_OPEN) is None
    assert pot.rows == []
    made = pot.tick(THURSDAY_OPEN + timedelta(minutes=2))
    assert made["month"] == "2026-12"
    assert len(pot.rows) == 6
    assert calls["n"] == 2


def test_names_missing_for_half_an_hour_still_get_bought():
    """Eight tries used to stop the book about sixteen minutes after the open."""
    store = StateStore.local()
    calls = {"n": 0}
    ready = {"ok": False}
    friday_open = datetime(2026, 12, 18, 14, 35, tzinfo=timezone.utc)  # 9:35 Eastern
    friday_print = int(friday_open.timestamp())

    def fetch(symbols):
        calls["n"] += 1
        rows = _quotes(friday_print, 70)(symbols)
        if not ready["ok"]:
            return {symbol: row for symbol, row in rows.items() if symbol not in ("AMD", "UBER")}
        return rows

    pot = _pot(store, fetch)
    for minutes in range(0, 32, 2):
        assert pot.tick(friday_open + timedelta(minutes=minutes)) is None
    assert pot.rows == []
    assert calls["n"] > 8
    page = pot.status(friday_open + timedelta(minutes=30))
    assert page["buys_done"] == 0
    amd = next(row for row in page["holdings"] if row["symbol"] == "AMD")
    uber = next(row for row in page["holdings"] if row["symbol"] == "UBER")
    assert amd["price"] is None and amd["stale"] is True
    assert uber["price"] is None and uber["stale"] is True
    ready["ok"] = True
    made = pot.tick(friday_open + timedelta(minutes=34))
    assert made["month"] == "2026-12"
    assert made["symbols"] == ["NBIS", "CRWV", "NVDA", "AMD", "GOOGL", "UBER"]
    each = round(10_000 / 12 / 6, 2)
    assert [row["spent"] for row in pot.rows] == [each] * 6
    assert pot.status(friday_open + timedelta(minutes=34))["buys_done"] == 1


def test_a_daily_bar_and_a_millisecond_stamp_still_count():
    friday_open = datetime(2026, 12, 18, 14, 35, tzinfo=timezone.utc)
    bar_time = int(friday_open.timestamp())
    payload = {
        "chart": {
            "result": [
                {
                    "timestamp": [bar_time],
                    "indicators": {"quote": [{"close": [210.5]}]},
                    "meta": {},
                }
            ]
        }
    }
    row = parse_yahoo_chart(payload, "amd")
    assert row["symbol"] == "AMD"
    assert row["price"] == pytest.approx(210.5)
    assert quote_is_for_session(row["as_of"] * 1000, friday_open) is True


def test_later_month_buys_once_and_a_restart_does_not_repeat_it():
    store = StateStore.local()
    pot = _pot(store, _quotes(MONDAY_PRINT, 50))
    pot.tick(MONDAY_OPEN)
    january = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)
    january_print = int(january.timestamp())
    pot.fetch = _quotes(january_print, 60)
    again = pot.tick(january)
    assert again["month"] == "2027-01"
    assert len(pot.rows) == 12
    restarted = _pot(store, _quotes(january_print, 60))
    assert restarted.tick(january) is None
    assert len(restarted.rows) == 12
    page = restarted.status(january)
    assert page["buys_done"] == 2
    assert page["invested"] == pytest.approx(round(10_000 / 12 / 6, 2) * 12, abs=0.02)


def test_stock_pot_does_not_change_crypto_equity_or_the_guard(monkeypatch):
    calls = {"n": 0}

    def fetch(symbols):
        calls["n"] += 1
        return {}

    monkeypatch.setattr("core.stock_benchmark.fetch_yahoo", fetch)
    monkeypatch.setattr("core.orchestrator.live_quote", lambda symbol: {"price": 50_000, "stale": False})
    monkeypatch.setattr("core.orchestrator.cached_quote", lambda symbol: {"price": 50_000, "stale": False})
    config = load_global_config("config/global.yaml")
    orchestrator = Orchestrator(config)
    orchestrator.risk = RiskManager(initial_equity=10_000)
    page = orchestrator.get_status()
    assert page["equity"] == pytest.approx(10_000)
    assert orchestrator.risk.halted is False
    assert orchestrator.guard.peak == pytest.approx(10_000)
    assert page["stocks"]["buys_done"] == 0
    assert page["stocks"]["tickers"] == ["NBIS", "CRWV", "NVDA", "AMD", "GOOGL", "UBER"]
    assert "stocks-body" in DASHBOARD_HTML
    assert "NANC" not in DASHBOARD_HTML
    assert "Congress" not in DASHBOARD_HTML
    # Sunday has no quote download. A later weekday may fetch, but never from this assertion's prices.
    assert calls["n"] in (0, 1)
