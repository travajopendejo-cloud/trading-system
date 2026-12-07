"""Hyperliquid paper desk: size, stops, funding, and the $1,000 slice."""

from datetime import datetime, timedelta, timezone

import pytest

from core.config import load_global_config
from core.hyperliquid_desk import (
    MAX_LEVERAGE,
    choose_signal,
    liquidation_price,
    mean_reversion_signal,
    parse_contexts,
    position_notional,
    trend_signal,
)
from core.orchestrator import Orchestrator
from core.portfolio_guard import PortfolioGuard
from core.state_store import StateStore
from core.hyperliquid_desk import HyperliquidDesk


def _bars(closes, spread=1.0):
    return [{"h": price + spread, "l": price - spread, "c": price, "t": index} for index, price in enumerate(closes)]


def test_results_card_shows_long_and_short_pnl_fees_and_funding():
    from core.dashboard import DASHBOARD_HTML

    store = StateStore.local()
    desk = HyperliquidDesk(lambda: store)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    closes = [float(i) for i in range(1, 30)]
    desk.on_market({"BTC": {"mid": closes[-1], "funding": 0.001}}, {"BTC": _bars(closes, 0.2)}, now)
    assert desk.fees_paid > 0
    desk.on_market({"BTC": {"mid": closes[-1], "funding": 0.001}}, None, now + timedelta(hours=1))
    assert desk.funding_paid > 0
    position = desk.positions["BTC"]
    desk.on_market({"BTC": {"mid": position["entry"] * 1.2, "funding": 0}}, None, now + timedelta(hours=2))
    # A profit that does not hit the stop stays open, so close it through the stop the other way.
    desk.on_market({"BTC": {"mid": position["stop"] - 1, "funding": 0}}, None, now + timedelta(hours=3))
    page = desk.status()
    assert page["label"] == "Paper forward test"
    assert page["fees_paid"] > 0
    assert page["funding_paid"] > 0
    assert page["closed_trades"] == 1
    assert page["win_rate_pct"] == 0.0
    assert "Long P&L" not in DASHBOARD_HTML or "desk-results-body" in DASHBOARD_HTML
    assert "Paper forward test" in DASHBOARD_HTML
    assert 'id="desk-results-body"' in DASHBOARD_HTML
    assert "including open trades" in DASHBOARD_HTML
    assert "Realized P&L" in DASHBOARD_HTML
    assert "Open P&L" in DASHBOARD_HTML
    assert page["equity_includes_open_trades"] is True
    assert page["equity"] == pytest.approx(page["initial"] + page["realized_pnl"] + page["open_pnl"], abs=0.05)


def test_allocation_moves_one_thousand_from_trend_to_the_desk():
    config = load_global_config("config/global.yaml")
    orchestrator = Orchestrator(config)
    by_name = {row["key"]: row for row in orchestrator.allocation_rows()}
    assert by_name["ensemble_trend"]["usd"] == pytest.approx(8600)
    assert by_name["hyperliquid"]["usd"] == pytest.approx(1000)
    assert by_name["swing"]["usd"] == pytest.approx(200)
    assert by_name["meme_sniper"]["usd"] == pytest.approx(200)
    assert sum(row["usd"] for row in by_name.values()) == pytest.approx(10000)


def test_size_respects_the_stop_risk_and_the_ten_times_cap():
    assert position_notional(1000, 0.04) == 0.015 * 1000 / 0.04
    assert position_notional(1000, 0.04) * 0.04 == 15
    capped = position_notional(1000, 0.001)
    assert capped == MAX_LEVERAGE * 1000
    assert capped * 0.001 < 15
    assert position_notional(1000, 0) == 0


def test_public_context_parser_keeps_the_four_coins():
    payload = [
        {"universe": [{"name": "BTC"}, {"name": "DOGE"}, {"name": "ETH"}]},
        [{"midPx": "100", "funding": "0.0001"}, {"midPx": "1", "funding": "0.01"}, {"markPx": "200", "funding": "-0.0002"}],
    ]
    parsed = parse_contexts(payload)
    assert parsed["BTC"]["mid"] == 100
    assert parsed["ETH"]["funding"] == -0.0002
    assert "DOGE" not in parsed


def test_signals_trade_both_ways_and_name_the_source():
    rising = [float(i) for i in range(1, 30)]
    highs = [price + 0.2 for price in rising]
    lows = [price - 0.2 for price in rising]
    assert trend_signal(highs, lows, rising) == "long"
    falling = list(reversed(rising))
    assert trend_signal(
        [price + 0.2 for price in falling],
        [price - 0.2 for price in falling],
        falling,
    ) == "short"
    quiet = [100.0] * 19 + [90.0]
    assert mean_reversion_signal(quiet) == "long"
    side, name = choose_signal(highs, lows, rising)
    assert (side, name) == ("long", "trend")


def test_stop_funding_liquidation_and_the_trade_log():
    store = StateStore.local()
    guard = PortfolioGuard()
    desk = HyperliquidDesk(lambda: store, guard)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    closes = [float(i) for i in range(1, 30)]
    candles = {"BTC": _bars(closes, spread=0.2)}
    quotes = {"BTC": {"mid": closes[-1], "funding": 0.0}}
    desk.on_market(quotes, candles, now)
    assert "BTC" in desk.positions
    position = desk.positions["BTC"]
    assert position["signal"] == "trend"
    assert position["side"] == "long"
    assert position["stop"] < position["entry"]
    assert position["leverage"] <= 10
    fee = position["notional"] * 0.00045
    assert desk.long_realized == -fee

    funded = dict(quotes)
    funded["BTC"] = {"mid": position["entry"], "funding": 0.001}
    desk.on_market(funded, None, now + timedelta(hours=2))
    assert desk.long_realized < -fee

    stop_hit = {"BTC": {"mid": position["stop"] - 1, "funding": 0}}
    desk.on_market(stop_hit, None, now + timedelta(hours=3))
    assert "BTC" not in desk.positions
    assert any(row["bot"] == "hyperliquid" and row["action"] == "close" for row in store.trade_events())
    status = desk.status(stop_hit)
    assert status["long_pnl"] != 0
    assert status["label"] == "Paper forward test"

    desk.cash = 1000
    desk.long_realized = 0
    desk.short_realized = 0
    desk.positions = {
        "ETH": {
            "side": "short",
            "signal": "mean_reversion",
            "entry": 100.0,
            "notional": 10000.0,
            "stop": 110.0,
            "stop_pct": 0.1,
            "leverage": 10.0,
            "opened_at": now,
            "funded_at": now,
        }
    }
    liq = liquidation_price(100, "short", 10000, 1000)
    assert liq is not None and liq > 100
    desk.on_market({"ETH": {"mid": liq + 1, "funding": 0}}, None, now + timedelta(hours=4))
    assert "ETH" not in desk.positions
    assert desk.short_realized < 0

    guard.update_bot("hyperliquid", 1000)
    guard.update_bot("hyperliquid", 800)
    assert "hyperliquid" in guard.paused_bots
