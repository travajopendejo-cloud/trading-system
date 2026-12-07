"""Trailing profit lock for the trend book. Paper only."""

from datetime import datetime, timezone

import pytest

from bots.ensemble_trend_bot import (
    EnsembleTrendBot,
    extreme_from_candles,
    history_interval,
    profit_lock_floor,
    profit_lock_should_close,
)
from core.trade_log import describe_event
from core.dashboard import DASHBOARD_HTML
from core.state_store import StateStore


class Config:
    name = "ensemble_trend"
    parameters = {"profit_lock_activate_pct": 0.10, "profit_lock_keep": 0.80, "shorts": True, "short_scale": 0.5}


def _bot(store=None):
    bot = EnsembleTrendBot(Config(), allocated_equity=8600, trading_mode="paper")
    if store is not None:
        bot.attach_store(store)
    return bot


def test_lock_turns_on_at_ten_percent_and_exits_at_seventy_percent_of_the_peak():
    # A short from 100 to 90 is a 10% gain. The floor keeps 70% of that gain.
    assert profit_lock_floor("short", 100, 91, 0.10, 0.70) is None
    assert profit_lock_floor("short", 100, 90, 0.10, 0.70) == pytest.approx(93)
    assert profit_lock_should_close("short", 100, 90, 90, 0.10, 0.70) is False
    # Peak gain is 20% at 80. Keeping 70% of that is a 14% gain, so the short closes above 86.
    assert profit_lock_should_close("short", 100, 85, 80, 0.10, 0.70) is False
    assert profit_lock_should_close("short", 100, 87, 80, 0.10, 0.70) is True
    # Keeping 80% of a 20% peak is a 16% gain. The short floor is 84 and the long floor is 116.
    assert profit_lock_floor("short", 100, 80, 0.10, 0.80) == pytest.approx(84)
    assert profit_lock_should_close("short", 100, 83, 80, 0.10, 0.80) is False
    assert profit_lock_should_close("short", 100, 85, 80, 0.10, 0.80) is True
    assert profit_lock_floor("long", 100, 120, 0.10, 0.70) == pytest.approx(114)
    assert profit_lock_should_close("long", 100, 115, 120, 0.10, 0.70) is False
    assert profit_lock_should_close("long", 100, 113, 120, 0.10, 0.70) is True
    assert profit_lock_floor("long", 100, 120, 0.10, 0.80) == pytest.approx(116)
    assert profit_lock_should_close("long", 100, 117, 120, 0.10, 0.80) is False
    assert profit_lock_should_close("long", 100, 115, 120, 0.10, 0.80) is True


def test_a_stale_mark_does_not_move_the_peak_or_close():
    bot = _bot()
    bot.weights = {"BTCUSDT": -0.175}
    bot.entry_prices = {"BTCUSDT": 100.0}
    bot.profit_peaks = {"BTCUSDT": {"side": "short", "best": 80.0}}
    assert bot.protect_profits("BTCUSDT", 87.0, True) is False
    assert bot.weights["BTCUSDT"] == -0.175
    assert bot.profit_peaks["BTCUSDT"]["best"] == 80.0


def test_first_live_mark_seeds_the_peak_and_does_not_close(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    bot = _bot(store)
    bot.weights = {"BTCUSDT": -0.175}
    bot.entry_prices = {"BTCUSDT": 59676.0}
    now = datetime(2026, 12, 6, 9, tzinfo=timezone.utc)
    assert bot.protect_profits("BTCUSDT", 44034.0, False, now) is False
    assert bot.weights["BTCUSDT"] == -0.175
    assert bot.profit_peaks["BTCUSDT"]["best"] == 44034.0
    view = bot.profit_lock_view("BTCUSDT")
    assert view["floor_price"] > 44034.0
    assert "rises" in view["profit_lock"]
    assert "80%" in view["profit_lock"]
    store.close()


def test_history_uses_one_minute_bars_only_while_the_gap_is_short():
    assert history_interval(30 * 60 * 1000)[0] == "1m"
    assert history_interval(20 * 24 * 3600 * 1000)[0] == "1h"
    assert extreme_from_candles([[0, 10, 12, 7, 11, 1], [1, 10, 9, 8, 8, 1]], "short") == 7
    assert extreme_from_candles([[0, 10, 12, 7, 11, 1], [1, 10, 15, 8, 8, 1]], "long") == 15


def test_the_best_price_comes_from_candle_extremes_not_the_first_mark(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    bot = _bot(store)
    bot.weights = {"BTCUSDT": -0.2}
    bot.entry_prices = {"BTCUSDT": 100.0}
    bot.paper_orders = [{"symbol": "BTCUSDT", "date": "2026-12-01", "side": "sell", "usd": 1720, "price": 100}]
    calls = {"n": 0}

    def fetch(symbol, timeframe, limit, start_ms=None):
        calls["n"] += 1
        assert symbol == "BTCUSDT"
        assert timeframe == "1h"
        return [[start_ms or 0, 80, 90, 70, 85, 1]]

    bot._candle_fetcher = fetch
    now = datetime(2026, 12, 6, 9, tzinfo=timezone.utc)
    # A short from 100 to a low of 70 is a 30% gain. Keeping 80% puts the floor at 76.
    assert bot.protect_profits("BTCUSDT", 75.0, False, now) is False
    assert calls["n"] == 1
    assert bot.profit_peaks["BTCUSDT"]["best"] == 70
    assert bot.profit_peaks["BTCUSDT"]["from_candles"] is True
    assert bot.protect_profits("BTCUSDT", 75.0, False, now) is False
    assert calls["n"] == 1
    assert bot.protect_profits("BTCUSDT", 77.0, False, now) is True
    assert bot.weights["BTCUSDT"] == 0
    store.close()


def test_exit_blocks_the_same_side_until_the_signal_resets_and_the_peak_reloads(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    bot = _bot(store)
    bot.weights = {"BTCUSDT": -0.2, "ETHUSDT": 0.2}
    bot.entry_prices = {"BTCUSDT": 100.0, "ETHUSDT": 100.0}
    now = datetime(2026, 12, 6, 9, tzinfo=timezone.utc)
    bot.protect_profits("BTCUSDT", 80.0, False, now)
    assert bot.protect_profits("BTCUSDT", 87.0, False, now) is True
    assert bot.weights["BTCUSDT"] == 0.0
    locked = next(event for event in store.trade_events() if event.get("reason") == "profit_lock")
    assert locked["action"] == "close"
    assert locked["recorded_at"] == "2026-12-06T09:00:00Z"
    assert locked["best_price"] == pytest.approx(80)
    assert locked["floor_price"] == pytest.approx(84)
    summary = describe_event(locked)
    assert "best" in summary
    assert "floor" in summary
    assert bot._apply_reentry_block({"BTCUSDT": -0.2, "ETHUSDT": 0.2})["BTCUSDT"] == 0.0
    armed = bot._apply_reentry_block({"BTCUSDT": 0.0, "ETHUSDT": 0.2})
    assert armed["BTCUSDT"] == 0.0
    assert bot.reentry_block["BTCUSDT"]["armed"] is True
    assert bot._apply_reentry_block({"BTCUSDT": -0.2})["BTCUSDT"] == -0.2
    assert "BTCUSDT" not in bot.reentry_block

    bot.weights = {"ETHUSDT": 0.2}
    bot.protect_profits("ETHUSDT", 120.0, False, now)
    assert bot.protect_profits("ETHUSDT", 113.0, False, now) is True
    assert bot.weights["ETHUSDT"] == 0.0

    reloaded = _bot()
    reloaded.attach_store(store)
    assert reloaded.profit_peaks == {}
    reloaded.weights = {"SOLUSDT": -0.1}
    reloaded.entry_prices = {"SOLUSDT": 100.0}
    reloaded.protect_profits("SOLUSDT", 70.0, False, now)
    again = _bot()
    again.attach_store(store)
    assert again.profit_peaks["SOLUSDT"]["best"] == 70.0
    assert "profit_lock" in DASHBOARD_HTML
    store.close()
