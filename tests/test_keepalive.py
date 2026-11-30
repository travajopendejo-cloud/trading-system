"""Keep-alive health check, saved paper state, and no second trade after a restart."""

from __future__ import annotations

import json
import time
import urllib.request

from bots.ensemble_trend_bot import EnsembleTrendBot
from core.daily_schedule import dates_to_catch_up
from core.dashboard import DashboardServer
from core.state_store import StateStore
from meme_sniper.core.risk import Position, SniperRiskManager


class Config:
    name = "ensemble_trend"
    parameters = {
        "regime_filter": False,
        "shorts": False,
        "target_vol": 0.5,
        "vol_lookback": 20,
        "rebalance_band": 0.0,
        "fee_rate": 0.001,
        "slippage_rate": 0.001,
        "per_coin_cap": 0.25,
        "gross_cap": 0.60,
    }


def _frame(n=80, start=100.0, step=1.0):
    close = [start + i * step for i in range(n)]
    return {
        "date": [f"{i:04d}" for i in range(n)],
        "high": [price + 1 for price in close],
        "low": [max(price - 1, 1) for price in close],
        "close": close,
    }


def test_health_answers_without_running_a_decision(tmp_path):
    calls = {"status": 0, "beat": 0}

    def status():
        calls["status"] += 1
        return {"storage_mode": "local"}

    def beat():
        calls["beat"] += 1

    server = DashboardServer(host="127.0.0.1", port=18791, get_status=status, touch_heartbeat=beat)
    server.start()
    try:
        body = None
        for _ in range(20):
            try:
                with urllib.request.urlopen("http://127.0.0.1:18791/health", timeout=1) as response:
                    body = json.loads(response.read().decode())
                break
            except Exception:
                time.sleep(0.05)
        assert body is not None
        assert body["ok"] is True
        assert calls["status"] == 0
        assert calls["beat"] == 1
    finally:
        server.stop()


def test_sqlite_round_trip_keeps_trades_positions_equity_and_pnl(tmp_path):
    path = tmp_path / "paper.db"
    store = StateStore.sqlite(str(path))
    store.save_bot(
        "ensemble_trend",
        {"last_decision_date": "2026-11-19", "weights": {"BTCUSDT": 0.2}, "equity": 8100, "orders": []},
    )
    store.save_orders(
        "ensemble_trend",
        [{"symbol": "BTCUSDT", "side": "buy", "usd": 100, "price": 101, "signal_price": 100, "mode": "paper", "date": "2026-11-19"}],
    )
    store.save_orders(
        "ensemble_trend",
        [{"symbol": "BTCUSDT", "side": "buy", "usd": 100, "price": 101, "signal_price": 100, "mode": "paper", "date": "2026-11-19"}],
    )
    store.replace_positions("ensemble_trend", [{"symbol": "BTCUSDT", "side": "long", "amount": 0.2, "entry_price": 100}])
    store.record_equity("ensemble_trend", 8100, "2026-11-19T00:00:00Z")
    store.save_blob("risk", {"equity": 10050, "daily_pnl": 50, "closed_trades": [{"pnl": 50}]})
    store.touch_heartbeat()
    store.close()

    again = StateStore.sqlite(str(path))
    assert again.mode == "sqlite"
    bot = again.load_bot("ensemble_trend")
    assert bot["last_decision_date"] == "2026-11-19"
    assert bot["weights"]["BTCUSDT"] == 0.2
    orders = again.load_orders("ensemble_trend")
    assert len(orders) == 1
    assert orders[0]["date"] == "2026-11-19"
    assert again.load_positions("ensemble_trend")[0]["amount"] == 0.2
    assert again.equity_history("ensemble_trend")[0]["equity"] == 8100
    assert again.load_blob("risk")["daily_pnl"] == 50
    assert again.last_heartbeat()
    again.close()


def test_restart_catches_up_missed_days_and_does_not_repeat_them(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    coins = {"BTCUSDT": _frame(30)}
    bot = EnsembleTrendBot(Config(), allocated_equity=8000, trading_mode="live")
    bot.attach_store(store)
    first = bot.catch_up(coins)
    assert first
    assert bot.last_decision_date == coins["BTCUSDT"]["date"][-1]
    assert bot.catch_up(coins) == []

    longer = _frame(32)
    caught = bot.catch_up({"BTCUSDT": longer})
    assert bot.last_decision_date == longer["date"][-1]
    assert {order["date"] for order in caught} <= {longer["date"][-2], longer["date"][-1]}
    assert bot.catch_up({"BTCUSDT": longer}) == []
    assert len(store.load_orders("ensemble_trend")) == len(bot.paper_orders)

    restored = EnsembleTrendBot(Config(), allocated_equity=8000, trading_mode="paper")
    restored.attach_store(store)
    assert restored.last_decision_date == longer["date"][-1]
    assert restored.catch_up({"BTCUSDT": longer}) == []
    store.close()


def test_first_start_does_not_replay_old_bars():
    assert dates_to_catch_up(["2026-11-17", "2026-11-18", "2026-11-19"], None) == ["2026-11-19"]
    assert dates_to_catch_up(["2026-11-17", "2026-11-18", "2026-11-19"], "2026-11-17") == [
        "2026-11-18",
        "2026-11-19",
    ]


def test_sniper_pnl_survives_a_reload(tmp_path):
    risk = SniperRiskManager(initial_capital=1000)
    risk.positions["mint"] = Position(key="mint", symbol="PEPE", amount=2, entry_price=1, token_address="mint")
    risk.capital = 998
    risk.daily_pnl = -2
    store = StateStore.sqlite(str(tmp_path / "sniper.db"))
    store.save_blob("meme_sniper", {"risk": risk.snapshot(), "seen_mints": ["mint"], "seen_signatures": []})
    store.close()
    loaded = StateStore.sqlite(str(tmp_path / "sniper.db")).load_blob("meme_sniper")
    fresh = SniperRiskManager(initial_capital=1000)
    fresh.restore(loaded["risk"])
    assert fresh.capital == 998
    assert fresh.daily_pnl == -2
    assert fresh.positions["mint"].symbol == "PEPE"
