"""The dashboard log records paper fills, including the shorts that are still open."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import pytest

from bots.ensemble_trend_bot import EnsembleTrendBot
from core.config import load_global_config
from core.dashboard import DASHBOARD_HTML, DashboardServer
from core.orchestrator import Orchestrator
from core.state_store import StateStore
from core.trade_log import describe_event, events_for_weight_change, net_logged_amount, reconcile_size_event
from meme_sniper.core.service import MemeSniperService
from meme_sniper.core.settings import load_sniper_config


class Config:
    name = "ensemble_trend"
    symbols = ["BTCUSDT"]
    parameters = {
        "regime_filter": False,
        "shorts": True,
        "short_scale": 0.5,
        "target_vol": 0.5,
        "vol_lookback": 20,
        "rebalance_band": 0.0,
        "fee_rate": 0.0,
        "slippage_rate": 0.0,
        "per_coin_cap": 0.35,
        "gross_cap": 1.5,
    }


def test_resize_below_one_percent_is_not_logged_and_a_real_change_is():
    tiny = events_for_weight_change(
        bot="ensemble_trend",
        symbol="BTCUSDT",
        old_weight=-0.175,
        new_weight=-0.1755,
        equity=9600,
        price=61550,
        entry_price=61550,
        reason="rebalance",
        decision_date="2026-11-29",
    )
    assert tiny == []
    opened = events_for_weight_change(
        bot="ensemble_trend",
        symbol="BTCUSDT",
        old_weight=0,
        new_weight=-0.175,
        equity=9600,
        price=61550,
        entry_price=None,
        reason="rebalance",
        decision_date="2026-11-29",
    )
    assert len(opened) == 1
    assert opened[0]["action"] == "open"
    assert opened[0]["side"] == "short"
    assert opened[0]["notional_usd"] == 1680
    assert describe_event(opened[0]) == "Opened short BTC 0.0273 @ $61,550 ($1,680) — rebalance"
    reduced = events_for_weight_change(
        bot="ensemble_trend",
        symbol="BTCUSDT",
        old_weight=-0.175,
        new_weight=-0.08,
        equity=9600,
        price=62000,
        entry_price=61550,
        reason="risk guard scale",
        decision_date="2026-11-30",
    )
    assert reduced[0]["action"] == "reduce"
    assert reduced[0]["reason"] == "risk guard scale"
    assert reduced[0]["realized_pnl"] is not None
    closed = events_for_weight_change(
        bot="ensemble_trend",
        symbol="BTCUSDT",
        old_weight=-0.175,
        new_weight=0,
        equity=9600,
        price=60000,
        entry_price=61550,
        reason="stop-out",
        decision_date="2026-12-01",
    )
    assert closed[0]["action"] == "close"
    assert closed[0]["reason"] == "stop-out"
    flipped = events_for_weight_change(
        bot="ensemble_trend",
        symbol="ETHUSDT",
        old_weight=-0.1,
        new_weight=0.1,
        equity=9600,
        price=1700,
        entry_price=1742,
        reason="rebalance",
        decision_date="2026-12-02",
    )
    assert [row["action"] for row in flipped] == ["close", "open"]
    assert flipped[0]["reason"] == "signal flip"


def test_sqlite_log_keeps_a_fill_once(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    event = events_for_weight_change(
        bot="ensemble_trend",
        symbol="BTCUSDT",
        old_weight=0,
        new_weight=-0.175,
        equity=9600,
        price=61550,
        entry_price=None,
        reason="rebalance",
        decision_date="2026-11-29",
    )[0]
    store.append_trade_events([event, event])
    rows = store.trade_events()
    assert len(rows) == 1
    assert rows[0]["notional_usd"] == 1680
    assert rows[0]["realized_pnl"] is None
    again = StateStore.sqlite(str(tmp_path / "paper.db"))
    assert len(again.trade_events()) == 1
    store.close()
    again.close()


def test_memory_fallback_keeps_the_log_too():
    store = StateStore.local()
    event = events_for_weight_change(
        bot="swing",
        symbol="SOLUSDT",
        old_weight=0,
        new_weight=0.2,
        equity=200,
        price=70,
        entry_price=None,
        reason="rebalance",
        decision_date="2026-11-29",
    )[0]
    store.append_trade_events([event])
    assert store.trade_events()[0]["action"] == "open"
    assert store.trade_events(limit=200)[0]["symbol"] == "SOLUSDT"


def test_open_positions_are_backfilled_once_and_status_shows_them(monkeypatch):
    monkeypatch.setattr(
        "core.orchestrator.live_quote",
        lambda symbol: {"price": None, "stale": True, "price_age_seconds": None, "source": None},
    )
    bot = EnsembleTrendBot(Config(), allocated_equity=9600, trading_mode="paper")
    bot.weights = {
        "BTCUSDT": -0.175,
        "ETHUSDT": -0.1631,
        "SOLUSDT": -0.1138,
        "HYPEUSDT": -0.0424,
    }
    bot.last_prices = {"BTCUSDT": 61550, "ETHUSDT": 1742.39, "SOLUSDT": 72.26, "HYPEUSDT": 66.06}
    bot.entry_prices = dict(bot.last_prices)
    bot.paper_orders = [
        {"symbol": "BTCUSDT", "date": "2026-11-29", "side": "sell", "usd": 1680, "price": 61550},
        {"symbol": "ETHUSDT", "date": "2026-11-29", "side": "sell", "usd": 1565.76, "price": 1742.39},
        {"symbol": "SOLUSDT", "date": "2026-11-29", "side": "sell", "usd": 1092.48, "price": 72.26},
    ]
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.bots["ensemble_trend"] = bot
    status = orchestrator.get_status()
    by_symbol = {row["symbol"]: row for row in status["trade_log"]}
    assert set(by_symbol) == set(bot.weights)
    btc = by_symbol["BTCUSDT"]
    assert btc["action"] == "open"
    assert btc["side"] == "short"
    assert btc["notional_usd"] == 1680
    assert btc["backfilled"] is False
    assert btc["recorded_at"] == "2026-11-29T00:00:00Z"
    assert btc["summary"] == "Opened short BTC 0.0273 @ $61,550 ($1,680)"
    hype = by_symbol["HYPEUSDT"]
    assert hype["backfilled"] is True
    assert hype["reason"] == "backfill"
    assert "backfill" in hype["summary"]
    assert len(orchestrator.get_status()["trade_log"]) == 4
    full = orchestrator.get_trade_log()
    assert len(full["trades"]) == 4
    assert full["trades"][0]["recorded_at"] >= full["trades"][-1]["recorded_at"]


def test_trades_endpoint_returns_the_log_and_unknown_paths_stay_missing():
    payload = {"trades": [{"summary": "Opened short BTC 0.0273 @ $61,550 ($1,680)"}]}
    server = DashboardServer(host="127.0.0.1", port=18793, get_trades=lambda: payload)
    server.start()
    try:
        body = None
        for _ in range(20):
            try:
                with urllib.request.urlopen("http://127.0.0.1:18793/api/trades", timeout=1) as response:
                    body = json.loads(response.read().decode())
                break
            except Exception:
                time.sleep(0.05)
        assert body == payload
        try:
            urllib.request.urlopen("http://127.0.0.1:18793/api/not-a-route", timeout=1)
            raise AssertionError("missing path should 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        server.stop()
    assert 'id="trade-log-body"' in DASHBOARD_HTML
    assert "Closed trades" in DASHBOARD_HTML
    assert 'id="trades-body"' in DASHBOARD_HTML


def test_daily_decision_logs_the_open_once(tmp_path):
    n = 420
    close = [100 + i for i in range(n)]
    frame = {
        "date": [f"{i:04d}" for i in range(n)],
        "high": [price + 1 for price in close],
        "low": [max(price - 1, 1) for price in close],
        "close": close,
    }
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    bot = EnsembleTrendBot(Config(), allocated_equity=9000, trading_mode="paper")
    bot.attach_store(store)
    day = frame["date"][-1]
    orders = bot.run_daily_decision({"BTCUSDT": frame}, day)
    assert orders
    rows = store.trade_events()
    assert rows
    assert rows[0]["action"] in {"open", "increase"}
    assert bot.run_daily_decision({"BTCUSDT": frame}, day) == []
    assert len(store.trade_events()) == len(rows)
    store.close()


def test_reconcile_makes_logged_coins_match_the_open_position(monkeypatch):
    monkeypatch.setattr(
        "core.orchestrator.live_quote",
        lambda symbol: {"price": None, "stale": True, "price_age_seconds": None, "source": None},
    )
    bot = EnsembleTrendBot(Config(), allocated_equity=9600, trading_mode="paper")
    bot.equity = 8000
    bot.weights = {"BTCUSDT": -0.175}
    bot.entry_prices = {"BTCUSDT": 100}
    bot.last_prices = {"BTCUSDT": 100}
    bot.paper_orders = [{"symbol": "BTCUSDT", "date": "2026-11-19", "side": "sell", "usd": 1400, "price": 100}]
    old = events_for_weight_change(
        bot="ensemble_trend",
        symbol="BTCUSDT",
        old_weight=0,
        new_weight=-0.175,
        equity=8000,
        price=100,
        entry_price=None,
        reason="rebalance",
        decision_date="2026-11-19",
    )[0]
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store.append_trade_events([old])
    orchestrator.bots["ensemble_trend"] = bot
    status = orchestrator.get_status()
    position = next(row for row in status["positions"] if row["symbol"] == "BTCUSDT")
    logged = orchestrator.store.trade_events()
    assert net_logged_amount(logged, "ensemble_trend", "BTCUSDT", "short") == pytest.approx(position["amount"])
    assert position["amount"] == pytest.approx(0.175 * 9600 / 100)
    added = [row for row in logged if row["action"] == "increase"]
    assert len(added) == 1
    assert added[0]["backfilled"] is True
    assert added[0]["amount"] == pytest.approx(0.175 * 1600 / 100)
    shown = next(row for row in status["trade_log"] if row["action"] == "increase")
    assert "Added to short BTC" in shown["summary"]
    orchestrator.get_status()
    assert len([row for row in orchestrator.store.trade_events() if row["action"] == "increase"]) == 1
    # The reported coin count follows the current allocation, not the stale saved book.
    assert bot._position_rows()[0]["amount"] == pytest.approx(position["amount"])


def test_reconcile_uses_a_later_fill_date_and_does_not_repeat():
    logged = [
        {
            "bot": "ensemble_trend",
            "symbol": "ETHUSDT",
            "side": "short",
            "action": "open",
            "amount": 10,
            "recorded_at": "2026-11-19T00:00:00Z",
        }
    ]
    position = {
        "bot": "ensemble_trend",
        "symbol": "ETHUSDT",
        "side": "short",
        "amount": 12,
        "entry_price": 100,
        "resized_at": "2026-11-21",
    }
    event = reconcile_size_event(position, logged)
    assert event is not None
    assert event["action"] == "increase"
    assert event["amount"] == 2
    assert event["backfilled"] is False
    assert event["recorded_at"] == "2026-11-21T00:00:00Z"
    logged.append(event)
    assert reconcile_size_event(position, logged) is None


def test_sniper_logs_an_open_and_skips_a_dust_reduce():
    service = MemeSniperService(load_sniper_config())
    service.store = StateStore.local()
    opened = service.sniper.risk.open_position("mint", "PEPE", 10, 1.5)
    assert opened is not None
    service._record_sniper_fills()
    rows = service.store.trade_events()
    assert len(rows) == 1
    assert rows[0]["action"] == "open"
    assert rows[0]["notional_usd"] == 15
    service.sniper.risk.reduce_position("mint", 0.01, 1.5, "tp1")
    service._record_sniper_fills()
    assert len(service.store.trade_events()) == 1
    service.sniper.risk.reduce_position("mint", 9.99, 1.2, "sl")
    service._record_sniper_fills()
    logged = service.store.trade_events()
    assert len(logged) == 2
    assert logged[0]["action"] == "close"
    assert logged[0]["reason"] == "stop-out"
    assert logged[0]["realized_pnl"] is not None
