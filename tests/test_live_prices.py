"""Live marks stay off the entry price when a fetch fails, and they move when the market does."""

import time
from datetime import datetime, timedelta, timezone

from bots.ensemble_trend_bot import EnsembleTrendBot, _btc_above_average, _btc_below_average
from core.config import load_global_config
from core.dashboard import DASHBOARD_HTML
from core.hyperliquid_desk import HyperliquidDesk
from core.orchestrator import Orchestrator
from core.state_store import StateStore


def _reset(prices) -> None:
    prices._BOOK.clear()
    prices._FRESH.clear()
    prices._FETCHED_AT = 0.0


def test_a_failed_fetch_keeps_the_last_good_price_and_flags_it(monkeypatch):
    import core.live_prices as prices

    _reset(prices)
    prices._BOOK["BTC"] = {"price": 51000.0, "at": time.time() - 120, "source": "hyperliquid"}
    monkeypatch.setattr(prices, "fetch_all_mids", lambda: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(prices, "fetch_fallback", lambda coin: None)
    row = prices.quote("BTCUSDT")
    assert row["price"] == 51000.0
    assert row["price"] != 61426.9
    assert row["stale"] is True
    assert row["price_age_seconds"] >= 120
    _reset(prices)


def test_marks_update_when_the_source_moves_and_fallback_fills_a_gap(monkeypatch):
    import core.live_prices as prices

    _reset(prices)
    state = {"BTC": 50000.0}

    def mids():
        return {"BTC": state["BTC"], "ETH": 1500.0, "SOL": 60.0}

    monkeypatch.setattr(prices, "fetch_all_mids", mids)
    monkeypatch.setattr(prices, "fetch_fallback", lambda coin: 63.0 if coin == "HYPE" else None)
    prices.refresh(force=True)
    assert prices.quote("BTC")["price"] == 50000.0
    assert prices.quote("BTC")["stale"] is False
    assert prices.quote("HYPEUSDT")["price"] == 63.0
    assert prices.quote("HYPEUSDT")["source"] == "fallback"
    state["BTC"] = 48000.0
    prices.refresh(force=True)
    moved = prices.quote("BTCUSDT")
    assert moved["price"] == 48000.0
    assert moved["stale"] is False
    _reset(prices)


def test_desk_status_does_not_replace_a_miss_with_the_entry(monkeypatch):
    import core.live_prices as prices

    _reset(prices)
    monkeypatch.setattr("core.hyperliquid_desk.post_info", lambda body, timeout=8.0: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(prices, "fetch_all_mids", lambda: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(prices, "fetch_fallback", lambda coin: None)
    now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    from core.hyperliquid_desk import STAKE_TOP_UPS

    desk = HyperliquidDesk(lambda: StateStore.local())
    desk.deposits = [dict(row) for row in STAKE_TOP_UPS]
    desk.cash = 1000
    desk.positions = {
        "BTC": {
            "side": "long",
            "signal": "trend",
            "entry": 61426.9,
            "notional": 250.0,
            "stop": 1000.0,
            "stop_pct": 0.04,
            "leverage": 0.25,
            "opened_at": now,
            "funded_at": now,
        }
    }
    desk.last_quotes = {"BTC": {"mid": 51981.0, "funding": 0.0, "at": now - timedelta(seconds=90), "stale": False}}
    desk.refresh_from_public(now)
    row = desk.status()["positions"][0]
    assert row["entry_price"] == 61426.9
    assert row["mark_price"] == 51981.0
    assert row["stale"] is True
    assert row["price_age_seconds"] >= 90
    held = desk.mark_equity()
    assert held < 1000

    monkeypatch.setattr(prices, "fetch_all_mids", lambda: {"BTC": 53000.0, "ETH": 1600.0, "SOL": 66.0, "HYPE": 64.0})
    desk.refresh_from_public(now + timedelta(seconds=5))
    moved = desk.status()["positions"][0]
    assert moved["mark_price"] == 53000.0
    assert moved["stale"] is False
    assert desk.mark_equity() != held
    _reset(prices)


def test_status_and_performance_share_the_mark_and_flag_a_stale_one(monkeypatch):
    marks = {"price": 51000.0, "stale": True, "price_age_seconds": 120, "source": "hyperliquid"}

    def feed(symbol):
        return dict(marks)

    monkeypatch.setattr("core.orchestrator.live_quote", feed)

    class Config:
        name = "ensemble_trend"
        symbols = ["BTCUSDT"]
        parameters = {"shorts": True, "short_scale": 0.5}

    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    bot = EnsembleTrendBot(Config(), allocated_equity=8600)
    bot.weights = {"BTCUSDT": -0.175}
    bot.entry_prices = {"BTCUSDT": 61550.0}
    orchestrator.bots["ensemble_trend"] = bot
    status = orchestrator.get_status()
    row = next(item for item in status["positions"] if item["symbol"] == "BTCUSDT")
    assert row["mark_price"] == 51000.0
    assert row["entry_price"] == 61550.0
    assert row["stale"] is True
    assert row["price_age_seconds"] == 120
    first = status["equity"]
    assert orchestrator.guard.equity == first
    marks.update({"price": 48000.0, "stale": False, "price_age_seconds": 1})
    second = orchestrator.get_status()
    moved = next(item for item in second["positions"] if item["symbol"] == "BTCUSDT")
    assert moved["mark_price"] == 48000.0
    assert moved["stale"] is False
    assert second["equity"] != first
    assert orchestrator.guard.equity == second["equity"]
    page = orchestrator.get_performance()
    trend = next(bot for bot in page["bots"] if bot["key"] == "ensemble_trend")
    assert trend["equity"] != trend["starting_equity"]
    assert "stale-warning" in DASHBOARD_HTML


def test_recent_daily_bars_extend_the_cache_and_the_filter_uses_the_latest_close():
    from backtest.data import extend_recent

    rows = [{"date": "2026-11-19", "open": 1, "high": 1, "low": 1, "close": 61550.0, "volume": 1}]

    def fetch(symbol, start):
        assert symbol == "BTCUSDT"
        assert start == "2026-11-19"
        return [
            dict(rows[0]),
            {"date": "2026-12-03", "open": 1, "high": 1, "low": 1, "close": 52000.0, "volume": 1},
            {"date": "2026-12-04", "open": 1, "high": 1, "low": 1, "close": 51000.0, "volume": 1},
        ]

    merged = extend_recent("BTCUSDT", rows, today="2026-12-04", fetch=fetch)
    assert [row["date"] for row in merged] == ["2026-11-19", "2026-12-03"]
    assert merged[-1]["close"] == 52000.0
    kept = extend_recent("BTCUSDT", rows, today="2026-12-04", fetch=lambda symbol, start: (_ for _ in ()).throw(OSError("down")))
    assert kept[-1]["close"] == 61550.0

    closes = [100.0] * 200 + [150.0]
    frame = {"date": [f"d{i:04d}" for i in range(len(closes))], "close": closes}
    assert _btc_above_average(frame)["d0200"] is True
    frame["close"][-1] = 50.0
    assert _btc_above_average(frame)["d0200"] is False
    assert _btc_below_average(frame)["d0200"] is True
