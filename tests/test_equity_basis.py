"""One realized-P&L figure for equity, the day, the drawdown, and the performance page."""

from datetime import datetime, timedelta, timezone

import pytest

from bots.ensemble_trend_bot import EnsembleTrendBot
from core.config import load_global_config
from core.orchestrator import Orchestrator
from core.state_store import StateStore
from core.trade_log import corrected_close_event, events_for_weight_change, migrate_realized_pnl


class FeeConfig:
    name = "ensemble_trend"
    parameters = {
        "profit_lock_activate_pct": 0.10,
        "profit_lock_keep": 0.80,
        "fee_rate": 0.001,
        "slippage_rate": 0.002,
    }


def _quote(price):
    return {"price": price, "stale": False, "price_age_seconds": 1, "source": "test"}


def test_a_close_is_sized_at_the_entry_and_the_logged_shorts_shrink():
    # These are the live profit-lock rows. Coins were |weight| * equity / exit.
    samples = [
        ("BTCUSDT", 0.03179029, 47341.5, 392.11, 311.05),
        ("ETHUSDT", 1.029623, 1461.7, 262.4, 223.44),
        ("SOLUSDT", 24.79509, 60.6975, 154.48, 140.10),
    ]
    cost = 0.003
    for symbol, amount, price, pnl, gross_target in samples:
        entry = price + pnl / amount
        gross = (entry - price) * (amount * price / entry)
        assert gross == pytest.approx(gross_target, abs=0.05)
        fix = corrected_close_event(
            {
                "bot": "ensemble_trend",
                "symbol": symbol,
                "side": "short",
                "action": "close",
                "amount": amount,
                "price": price,
                "notional_usd": round(amount * price, 2),
                "realized_pnl": pnl,
                "reason": "profit_lock",
            },
            cost,
        )
        coins = amount * price / entry
        net = gross - coins * price * cost
        assert fix["realized_pnl"] == pytest.approx(net, abs=0.02)
        assert fix["realized_pnl"] < gross
        assert fix["price"] > price
        logged = events_for_weight_change(
            bot="ensemble_trend",
            symbol=symbol,
            old_weight=-(amount * price) / 8600,
            new_weight=0,
            equity=8600,
            price=price,
            entry_price=entry,
            reason="profit_lock",
            decision_date="2026-12-07",
        )[0]
        assert logged["realized_pnl"] == pytest.approx(gross, abs=0.05)
        assert logged["pnl_basis"] == "entry"


def test_a_rebalance_reduce_is_resized_without_a_second_fee():
    price = 72.75862
    amount = 4.6531563
    pnl = -5.79
    fix = corrected_close_event(
        {
            "bot": "ensemble_trend",
            "symbol": "SOLUSDT",
            "side": "short",
            "action": "reduce",
            "amount": amount,
            "price": price,
            "notional_usd": 338.56,
            "realized_pnl": pnl,
            "reason": "rebalance",
        },
        0.003,
    )
    assert fix["price"] == pytest.approx(price)
    assert fix["realized_pnl"] != pytest.approx(pnl)
    assert fix["pnl_basis"] == "entry"


def test_migration_is_idempotent_and_leaves_new_rows_alone(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    store.append_trade_events(
        [
            {
                "event_key": "ensemble_trend|2026-12-07|BTCUSDT|close|short",
                "recorded_at": "2026-12-07T00:00:00Z",
                "bot": "ensemble_trend",
                "symbol": "BTCUSDT",
                "side": "short",
                "action": "close",
                "amount": 0.03179029,
                "price": 47341.5,
                "notional_usd": 1505.0,
                "realized_pnl": 392.11,
                "reason": "profit_lock",
                "backfilled": False,
            }
        ]
    )
    assert migrate_realized_pnl(store, 0.003) == 1
    once = store.trade_events()[0]["realized_pnl"]
    assert once == pytest.approx(307.47, abs=0.05)
    assert migrate_realized_pnl(store, 0.003) == 0
    assert store.trade_events()[0]["realized_pnl"] == once

    fresh = events_for_weight_change(
        bot="ensemble_trend",
        symbol="ETHUSDT",
        old_weight=-0.2,
        new_weight=0,
        equity=8600,
        price=80,
        entry_price=100,
        reason="profit_lock",
        decision_date="2026-12-08",
    )[0]
    store.append_trade_events([fresh])
    assert migrate_realized_pnl(store, 0.003) == 0
    kept = next(row for row in store.trade_events() if row["symbol"] == "ETHUSDT")
    assert kept["realized_pnl"] == fresh["realized_pnl"]
    store.close()


def test_closing_changes_equity_only_by_fees_and_matches_performance(monkeypatch):
    monkeypatch.setattr("core.orchestrator.live_quote", lambda symbol: _quote(85.0))
    store = StateStore.local()
    bot = EnsembleTrendBot(FeeConfig(), allocated_equity=8600, trading_mode="paper")
    bot.attach_store(store)
    bot.weights = {"BTCUSDT": -0.2}
    bot.entry_prices = {"BTCUSDT": 100.0}
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store = store
    orchestrator.bots["ensemble_trend"] = bot

    before = orchestrator.get_status()
    bot.profit_peaks["BTCUSDT"] = {"side": "short", "best": 80.0, "from_candles": True, "checked_at": 9_999_999_999_999}
    after = orchestrator.get_status()
    page = orchestrator.get_performance()

    coins = 0.2 * 8600 / 100
    cost = 0.001 + 0.002
    assert bot.weights["BTCUSDT"] == 0
    assert before["equity"] - after["equity"] == pytest.approx(coins * 85 * cost, abs=0.05)
    assert after["equity"] == pytest.approx(page["portfolio"]["equity"], abs=0.01)
    assert after["equity"] > before["initial_equity"]


def test_day_open_gains_closes_from_before_today_and_the_peak_stays_a_real_high(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    today = datetime.now(timezone.utc).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    store.append_trade_events(
        [
            {
                "event_key": "ensemble_trend|old|ETHUSDT|close|short",
                "recorded_at": yesterday + "T00:00:00Z",
                "bot": "ensemble_trend",
                "symbol": "ETHUSDT",
                "side": "short",
                "action": "close",
                "amount": 1.029623,
                "price": 1461.7,
                "notional_usd": 1505.0,
                "realized_pnl": 262.4,
                "reason": "profit_lock",
                "backfilled": False,
            }
        ]
    )
    store.save_blob("daily_baseline", {"day": today.isoformat(), "open_equity": 10214.29})
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store = store
    orchestrator._daily_pnl(10550)
    saved = store.load_blob("daily_baseline")
    assert saved["trade_log_basis"] is True
    assert saved["open_equity"] > 10214.29
    # Corrected ETH close is about 219, not the logged 262.
    assert saved["open_equity"] == pytest.approx(10214.29 + 219.60, abs=0.5)

    peaked = Orchestrator(load_global_config("config/global.yaml"))
    peaked.store = StateStore.sqlite(str(tmp_path / "peak.db"))
    peaked.guard.peak = 10956
    peaked.guard.equity = 10550
    peaked._rebase_peak_once(10550)
    assert peaked.guard.peak == 10956
    assert peaked.guard.state == "normal"
    assert peaked.guard.portfolio_drawdown() == pytest.approx((10550 - 10956) / 10956 * 100, abs=0.01)

    phantom = Orchestrator(load_global_config("config/global.yaml"))
    phantom.store = StateStore.sqlite(str(tmp_path / "phantom.db"))
    phantom.guard.peak = 20000
    phantom.guard.equity = 10550
    phantom._rebase_peak_once(10550)
    assert phantom.guard.peak == 10550
    assert phantom.guard.state == "normal"
    store.close()
    peaked.store.close()
    phantom.store.close()
