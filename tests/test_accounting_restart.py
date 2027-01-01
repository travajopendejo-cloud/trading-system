"""Headline equity, sniper cash, and daily P&L must survive a restart."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.config import load_global_config
from core.meme_price_fix import migrate_meme_prices, sniper_cash_from_history
from core.orchestrator import Orchestrator
from core.risk import RiskManager
from core.state_store import StateStore
from meme_sniper.core.service import MemeSniperService
from meme_sniper.core.settings import load_sniper_config


# Live paper meme fills. Cash starts at $200. After every buy and sell the
# unrounded book is $156.2346, which is $156.23 to the cent.
LIVE_MEME_FILLS = [
    ("open|meme_sniper|Pois|long|0.00199818", "2026-12-04T19:44:19.977489+00:00", "Pois", "open", 12511.386, 0.00199818, None, "rebalance"),
    ("meme_sniper|pois-close", "2026-12-04T22:54:48.293001+00:00", "Pois", "close", 12511.386, 0.0009715, -12.85, "stop-out"),
    ("open|meme_sniper|STONK|long|0.0507756", "2026-12-07T09:10:45.301055+00:00", "STONK", "open", 492.3625, 0.0507756, None, "rebalance"),
    ("meme_sniper|stonk-reduce", "2026-12-08T02:57:37.713334+00:00", "STONK", "reduce", 246.18124, 0.04999756, -0.19, "2x"),
    ("meme_sniper|stonk-close", "2026-12-08T03:02:44.212951+00:00", "STONK", "close", 246.18124, 0.04999756, -0.19, "3x"),
    ("open|meme_sniper|CLAUDIA|long|0.01479", "2026-12-08T18:22:57.844858+00:00", "CLAUDIA", "open", 1690.3313, 0.01479, None, "rebalance"),
    ("meme_sniper|claudia-reduce", "2026-12-08T19:38:39.427140+00:00", "CLAUDIA", "reduce", 845.16565, 0.0144942, -0.25, "2x"),
    ("meme_sniper|claudia-close", "2026-12-08T19:43:52.328153+00:00", "CLAUDIA", "close", 845.16565, 0.0144942, -0.25, "3x"),
    ("open|meme_sniper|TWO|long|0.00531318", "2026-12-15T10:46:59.460773+00:00", "TWO", "open", 4705.2803, 0.00531318, None, "rebalance"),
    ("meme_sniper|two-close-1", "2026-12-16T12:50:18.207795+00:00", "TWO", "close", 4705.2803, 0.0034545, -8.75, "stop-out"),
    ("open|meme_sniper|TWO|long|0.00259896", "2026-12-18T14:02:56.151941+00:00", "TWO", "open", 9619.232, 0.00259896, None, "rebalance"),
    ("meme_sniper|two-close-2", "2027-01-01T07:05:08.120178+00:00", "TWO", "close", 9619.232, 0.00038553, -21.29, "stop-out"),
]


def _event(key, at, bot, symbol, action, amount, price, pnl, reason=""):
    return {
        "event_key": key,
        "recorded_at": at,
        "bot": bot,
        "symbol": symbol,
        "side": "long",
        "action": action,
        "amount": amount,
        "price": price,
        "notional_usd": round(float(amount) * float(price), 2),
        "realized_pnl": pnl,
        "reason": reason,
        "backfilled": False,
        "pnl_basis": "pair" if bot == "meme_sniper" else "",
    }


def _meme_events():
    today = datetime.now(timezone.utc).date().isoformat()
    rows = []
    for key, at, symbol, action, amount, price, pnl, reason in LIVE_MEME_FILLS:
        stamp = at
        if key == "meme_sniper|two-close-2":
            stamp = today + "T07:05:08.120178+00:00"
        rows.append(_event(key, stamp, "meme_sniper", symbol, action, amount, price, pnl, reason))
    return rows


def _sniper_service(store):
    config = load_sniper_config()
    config["capital"]["initial"] = 200
    service = MemeSniperService(config)
    service.store = store
    service.sniper.risk.initial_capital = 200
    saved = store.load_blob("meme_sniper")
    service.restore_state(saved if isinstance(saved, dict) else None)
    service.sniper.risk.initial_capital = 200
    return service


def _book(tmp_path, today_open=10000.0):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    today = datetime.now(timezone.utc).date().isoformat()
    events = _meme_events()
    events.extend(
        [
            {
                **_event("ensemble|btc|close", "2026-12-06T00:00:00Z", "ensemble_trend", "BTCUSDT", "close", 0.01, 90000, 641.26),
                "pnl_basis": "entry",
            },
            _event("hyperliquid|btc|close", "2026-12-09T00:00:00Z", "hyperliquid", "BTC", "close", 1.0, 100.0, -10.0),
        ]
    )
    store.append_trade_events(events)
    store.save_blob(
        "meme_sniper",
        {
            "risk": {
                "capital": 186.28,
                "daily_pnl": 0.0,
                "daily_reset": today,
                "positions": [],
                "closed_trades": [
                    {
                        "symbol": "TWO",
                        "amount": 9619.232,
                        "entry_price": 0.00259896,
                        "exit_price": 0.00038553,
                        "pnl": -21.29,
                        "reason": "stop-out",
                        "opened_at": "2026-12-18T14:02:56+00:00",
                        "closed_at": today + "T07:05:08+00:00",
                    }
                ],
            }
        },
    )
    store.save_blob(
        "meme_price_migration",
        {
            "version": 1,
            "capital_before": 18389.77,
            "daily_before": 0.0,
            "daily_reset": "2026-12-11",
            "daily_open_adjusted": True,
            "events": {
                "meme_sniper|stonk-close": {
                    "symbol": "STONK",
                    "amount": 246.18124,
                    "recorded_at": "2026-12-08T03:02:44.212951+00:00",
                    "original_pnl": 5991.86,
                    "corrected": {
                        "price": 0.04999756,
                        "notional_usd": 12.31,
                        "realized_pnl": -0.19,
                        "pnl_basis": "pair",
                    },
                }
            },
        },
    )
    store.save_blob(
        "daily_baseline",
        {"day": today, "open_equity": today_open, "trade_log_basis": True},
    )
    store.save_blob("equity_peak_basis", {"version": 3, "peak": 10957.0, "owner_peak_applied": True})
    return store


def _orchestrator(store):
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store = store
    orchestrator.risk = RiskManager(initial_equity=10_000)
    orchestrator.risk.peak_equity = 10957.0
    orchestrator.guard.peak = 10957.0
    orchestrator.guard.equity = 10568.20
    service = _sniper_service(store)
    orchestrator.meme_sniper = service
    desk = orchestrator.hyperliquid
    desk.long_realized = -10.0
    desk.cash = 1000.0 - 10.0
    return orchestrator


def test_price_correction_rerun_does_not_rewind_later_sniper_cash(tmp_path):
    store = _book(tmp_path)
    risk = store.load_blob("meme_sniper")["risk"]
    risk["capital"] = 156.23
    risk["daily_pnl"] = -21.29
    store.save_blob("meme_sniper", {"risk": risk})

    assert migrate_meme_prices(store, quote_at=lambda *args, **kwargs: None, cost_rate=0.02) == 0
    again = store.load_blob("meme_sniper")["risk"]
    assert again["capital"] == pytest.approx(156.23)
    assert again["daily_pnl"] == pytest.approx(-21.29)
    store.close()


def test_headline_equity_reconciles_to_trades_and_deposit_and_survives_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.orchestrator.live_quote",
        lambda symbol: {"price": None, "stale": True, "price_age_seconds": None, "source": None},
    )
    store = _book(tmp_path)
    expected_cash = round(sniper_cash_from_history(store.trade_events(), 200.0), 2)
    assert expected_cash == pytest.approx(156.23)

    first = _orchestrator(store)
    status = first.get_status()
    page = first.get_performance()
    logged = sum(
        float(event["realized_pnl"])
        for event in store.trade_events()
        if event.get("action") in ("close", "reduce") and event.get("realized_pnl") is not None
    )
    history = 10_000 + logged
    today = datetime.now(timezone.utc).date().isoformat()
    realized_before_today = sum(
        float(event["realized_pnl"])
        for event in store.trade_events()
        if event.get("action") in ("close", "reduce")
        and event.get("realized_pnl") is not None
        and str(event.get("recorded_at") or "")[:10] < today
    )

    assert first.hyperliquid.deposited == 4000
    assert first.hyperliquid.contributed == 5000
    assert first.hyperliquid.status()["paused"] is False
    assert status["sniper"]["capital"] == pytest.approx(156.23, abs=0.005)
    assert status["sniper"]["daily_pnl"] == pytest.approx(-21.29, abs=0.005)
    assert status["equity"] == pytest.approx(history, abs=0.01)
    assert status["equity"] + first.hyperliquid.deposited == pytest.approx(history + 4000, abs=0.01)
    assert status["equity"] == pytest.approx(page["portfolio"]["equity"], abs=0.01)
    assert page["bots"]
    sniper_row = next(row for row in page["bots"] if row["key"] == "meme_sniper")
    assert sniper_row["equity"] == pytest.approx(156.23, abs=0.01)
    # A restart that measured the day from $10,000 would print about $568.
    assert status["daily_pnl"] == pytest.approx(status["equity"] - (10_000 + realized_before_today), abs=0.05)
    assert abs(status["daily_pnl"] - (status["equity"] - 10_000)) > 100
    assert first.guard.peak == pytest.approx(10957.0)
    assert status["storage_mode"] in ("database", "postgres", "sqlite")

    restarted = _orchestrator(store)
    again = restarted.get_status()
    again_page = restarted.get_performance()
    assert again["sniper"]["capital"] == pytest.approx(156.23, abs=0.005)
    assert again["sniper"]["daily_pnl"] == pytest.approx(-21.29, abs=0.005)
    assert again["equity"] == pytest.approx(history, abs=0.01)
    assert again["equity"] == pytest.approx(again_page["portfolio"]["equity"], abs=0.01)
    assert again["daily_pnl"] == pytest.approx(status["daily_pnl"], abs=0.05)
    assert migrate_meme_prices(store, quote_at=lambda *args, **kwargs: None, cost_rate=0.02) == 0
    assert store.load_blob("meme_sniper")["risk"]["capital"] == pytest.approx(156.23)
    assert store.load_blob("meme_sniper")["risk"]["daily_pnl"] == pytest.approx(-21.29)
    store.close()


def test_daily_pnl_after_restart_uses_persisted_previous_close(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "day.db"))
    today = datetime.now(timezone.utc).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    store.save_blob(
        "daily_baseline",
        {
            "day": yesterday,
            "open_equity": 10400.0,
            "last_marked": 10550.25,
            "trade_log_basis": True,
        },
    )
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store = store
    assert orchestrator._daily_pnl(10540.00) == pytest.approx(10540.00 - 10550.25, abs=0.02)
    saved = store.load_blob("daily_baseline")
    assert saved["day"] == today.isoformat()
    assert saved["open_equity"] == pytest.approx(10550.25, abs=0.02)
    assert saved["last_marked"] == pytest.approx(10540.00, abs=0.02)

    restarted = Orchestrator(load_global_config("config/global.yaml"))
    restarted.store = store
    assert restarted._daily_pnl(10541.10) == pytest.approx(10541.10 - 10550.25, abs=0.02)
    store.close()
