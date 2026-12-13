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
    assert page["equity"] == pytest.approx(
        page["initial"] + page["deposited"] + page["realized_pnl"] + page["open_pnl"],
        abs=0.05,
    )
    assert "stake_line" in DASHBOARD_HTML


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


def test_normal_mode_cannot_reach_one_thousand_without_breaking_the_risk_rule():
    """The 1.5% rule, not a hidden dollar cap, is what keeps a trade under $1,000.

    Live stops are 3% (mean reversion) and 4% (trend). On the desk's own
    stake those stops risk $15 in normal mode and $7.50 on probation.
    Forcing a $1,000 position would risk $30 or $40.
    """
    from core.hyperliquid_desk import PROBATION_RISK, REVERT_STOP, RISK_FRACTION, TREND_STOP
    from core.hyperliquid_research import MAX_DRAWDOWN

    stake = 1000.0
    # Account equity on 13 Dec 2026. The desk does not size off this number.
    account = 10526.82
    live_desk = 884.50
    assert RISK_FRACTION == 0.015
    assert PROBATION_RISK == 0.0075
    assert MAX_LEVERAGE == 10
    assert MAX_DRAWDOWN == 30
    assert REVERT_STOP == 0.03
    assert TREND_STOP == 0.04

    normal = {
        REVERT_STOP: position_notional(stake, REVERT_STOP),
        TREND_STOP: position_notional(stake, TREND_STOP),
    }
    assert normal[REVERT_STOP] == 500
    assert normal[TREND_STOP] == 375
    for stop, sized in normal.items():
        assert sized < 1000
        assert sized * stop == pytest.approx(RISK_FRACTION * stake)
        assert sized <= MAX_LEVERAGE * stake
        # A $1,000 fill at the same stop loses more than 1.5% of the stake.
        assert 1000 * stop > RISK_FRACTION * stake

    # Even the whole ~$10.5k account would still be inside 1.5% at a $1,000
    # fill, because $30 or $40 is less than 1.5% of $10,526.82. The desk's
    # risk budget is its own stake, so that larger base is not used.
    assert 1000 * REVERT_STOP < RISK_FRACTION * account
    assert position_notional(account, TREND_STOP) == pytest.approx(RISK_FRACTION * account / TREND_STOP)
    assert position_notional(account, TREND_STOP) > 1000

    # Current desk mark, normal mode, still well under $1,000.
    assert position_notional(live_desk, REVERT_STOP) == pytest.approx(442.25)
    assert position_notional(live_desk, TREND_STOP) == pytest.approx(331.6875)
    probation = position_notional(live_desk, REVERT_STOP, risk_fraction=PROBATION_RISK)
    assert probation == pytest.approx(position_notional(live_desk, REVERT_STOP) / 2)
    assert probation * REVERT_STOP == pytest.approx(PROBATION_RISK * live_desk)

    # Normal mode does reach $1,000 when a stop is 1.5% of price: that loses
    # exactly $15 on the $1,000 stake, at 1x, under the 10x cap. The live
    # 3% and 4% stops are wider than that, so they do not.
    assert position_notional(stake, RISK_FRACTION) == pytest.approx(1000)
    assert position_notional(stake, RISK_FRACTION) * RISK_FRACTION == pytest.approx(15)
    assert position_notional(stake, RISK_FRACTION) <= MAX_LEVERAGE * stake
    assert position_notional(stake, RISK_FRACTION, risk_fraction=PROBATION_RISK) == pytest.approx(500)

    # 10% drawdown cuts the leverage ceiling in half. It binds for a 0.1% stop
    # and does not bind for the live 4% stop, which is already under 5x.
    assert position_notional(stake, 0.001, scale=0.5) == 5 * stake
    assert position_notional(stake, TREND_STOP, scale=0.5) == normal[TREND_STOP]
    guard = PortfolioGuard()
    guard.update_portfolio(10_000)
    guard.update_portfolio(9_000)
    assert guard.state == "halved"
    assert guard.exposure_scale("hyperliquid") == 0.5

    desk = HyperliquidDesk()
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    closes = [float(i) for i in range(1, 30)]
    desk.on_market({"BTC": {"mid": closes[-1], "funding": 0}}, {"BTC": _bars(closes, 0.2)}, now)
    opened = desk.positions["BTC"]
    assert opened["signal"] == "trend"
    # The top-up is already in cash, so this open is sized on the $5,000 stake.
    assert opened["notional"] == pytest.approx(0.015 * 5000 / 0.04)
    assert opened["notional"] * opened["stop_pct"] == pytest.approx(0.015 * 5000)
    assert opened["leverage"] <= 10

    probation_desk = HyperliquidDesk()
    probation_desk.probation = True
    probation_desk.on_market({"BTC": {"mid": closes[-1], "funding": 0}}, {"BTC": _bars(closes, 0.2)}, now)
    assert probation_desk.positions["BTC"]["notional"] == pytest.approx(0.0075 * 5000 / 0.04)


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


def test_top_up_scales_the_brake_and_leaves_pnl_and_probation_alone():
    from core.hyperliquid_desk import stake_text

    store = StateStore.local()
    desk = HyperliquidDesk(lambda: store)
    desk.probation = True
    desk.closed = [{"side": "long", "pnl": -1.0, "signal": "trend"}] * 22
    desk.long_realized = -206.74
    desk.short_realized = 0.0
    desk.cash = 1000.0 - 206.74
    desk.brake_baseline = 821.05
    desk.brake_baseline_set_at = "2026-12-05T12:28:49Z"
    # Open profit makes equity $886 before the deposit. 92.74 on a $927.40 long.
    desk.positions = {
        "BTC": {
            "side": "long",
            "signal": "mean_reversion",
            "entry": 100.0,
            "notional": 927.4,
            "stop": 97.0,
            "stop_pct": 0.03,
            "leverage": 1.0,
            "opened_at": datetime(2026, 12, 5, tzinfo=timezone.utc),
            "funded_at": datetime(2026, 12, 5, tzinfo=timezone.utc),
        }
    }
    quotes = {"BTC": {"mid": 110.0, "funding": 0.0}}
    equity_before = desk.mark_equity(quotes)
    assert equity_before == pytest.approx(886.0)
    assert desk.apply_top_ups(quotes) is True
    assert desk.apply_top_ups(quotes) is False
    factor = (equity_before + 4000.0) / equity_before
    assert desk.cash == pytest.approx(1000.0 - 206.74 + 4000.0)
    assert desk.mark_equity(quotes) == pytest.approx(4886.0)
    assert desk.contributed == 5000
    assert desk.deposited == 4000
    assert desk.long_realized == pytest.approx(-206.74)
    assert desk.probation is True
    assert desk.mode == "probation"
    assert len(desk.closed) == 22
    assert desk.risk_paused is False
    assert desk.brake_baseline == pytest.approx(821.05 * factor, abs=0.01)
    assert desk.pause_level == pytest.approx(desk.brake_baseline * 0.85, abs=0.01)
    before_gap = (equity_before - 821.05) / 821.05
    after_gap = (desk.mark_equity(quotes) - desk.brake_baseline) / desk.brake_baseline
    assert after_gap == pytest.approx(before_gap, abs=1e-6)
    page = desk.status(quotes)
    assert page["stake_line"] == "Stake $5,000 (incl. $4,000 top-up on Dec 13)"
    assert page["stake_line"] == stake_text(5000, page["deposits"])
    assert page["return_pct"] == pytest.approx((4886.0 - 5000.0) / 5000.0 * 100.0, abs=0.01)
    assert page["win_rate_pct"] == 0.0
    assert page["closed_trades"] == 22
    assert page["equity"] == pytest.approx(
        page["initial"] + page["deposited"] + page["realized_pnl"] + page["open_pnl"],
        abs=0.01,
    )

    restarted = HyperliquidDesk(lambda: store)
    restarted.load()
    assert restarted.cash == pytest.approx(desk.cash)
    assert restarted.deposited == 4000
    assert restarted.brake_baseline == pytest.approx(desk.brake_baseline)
    assert restarted.long_realized == pytest.approx(-206.74)
    assert restarted.probation is True
    assert len(restarted.closed) == 22


def test_sizing_on_the_topped_up_desk_stays_inside_the_risk_rules():
    equity = 4886.0
    probation = position_notional(equity, 0.03, risk_fraction=0.0075)
    normal_revert = position_notional(equity, 0.03)
    normal_trend = position_notional(equity, 0.04)
    assert probation == pytest.approx(1221.5)
    assert normal_revert == pytest.approx(2443.0)
    assert normal_trend == pytest.approx(1832.25)
    assert probation * 0.03 == pytest.approx(0.0075 * equity)
    assert normal_revert * 0.03 == pytest.approx(0.015 * equity)
    assert normal_trend * 0.04 == pytest.approx(0.015 * equity)
    assert position_notional(equity, 0.001) == MAX_LEVERAGE * equity
    assert position_notional(equity, 0.001, scale=0.5) == 0.5 * MAX_LEVERAGE * equity
    assert probation <= MAX_LEVERAGE * equity


def test_headline_equity_counts_trades_and_treats_the_deposit_as_capital():
    store = StateStore.local()
    trades = [
        ("ensemble|btc|close", "2026-12-06T00:00:00Z", "ensemble_trend", "BTCUSDT", "close", 1.11),
        ("meme|pepe|close", "2026-12-07T01:00:00Z", "meme_sniper", "PEPE", "close", 2.22),
        ("swing|sol|reduce", "2026-12-08T00:00:00Z", "swing", "SOLUSDT", "reduce", -0.33),
        ("hyperliquid|btc|close", "2026-12-09T00:00:00Z", "hyperliquid", "BTC", "close", -10.0),
    ]
    store.append_trade_events(
        [
            {
                "event_key": key,
                "recorded_at": stamp,
                "bot": bot,
                "symbol": symbol,
                "side": "long",
                "action": action,
                "amount": 1.0,
                "price": 100.0,
                "notional_usd": 100.0,
                "realized_pnl": pnl,
                "reason": "test",
                "backfilled": False,
            }
            for key, stamp, bot, symbol, action, pnl in trades
        ]
    )
    from core.risk import RiskManager

    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store = store
    orchestrator.risk = RiskManager(initial_equity=10_000)
    orchestrator.risk.peak_equity = 10957.0
    orchestrator.guard.peak = 10957.0
    orchestrator.guard.equity = 10526.82
    desk = orchestrator.hyperliquid
    desk.long_realized = -10.0
    desk.cash = 1000.0 - 10.0
    status = orchestrator.get_status()
    page = orchestrator.get_performance()
    logged = sum(
        float(event["realized_pnl"])
        for event in store.trade_events()
        if event.get("action") in ("close", "reduce") and event.get("realized_pnl") is not None
    )
    history = 10_000 + logged
    assert desk.deposited == 4000
    assert desk.contributed == 5000
    assert status["hyperliquid"]["stake_line"] == "Stake $5,000 (incl. $4,000 top-up on Dec 13)"
    assert status["hyperliquid"]["realized_pnl"] == pytest.approx(-10.0)
    # Trade history plus the deposit, with the deposit kept out of profit.
    assert status["equity"] == pytest.approx(history, abs=0.005)
    assert status["equity"] + desk.deposited == pytest.approx(history + 4000, abs=0.005)
    assert status["equity"] == pytest.approx(page["portfolio"]["equity"], abs=0.005)
    assert orchestrator.guard.peak == pytest.approx(10957.0)
    assert orchestrator.risk.peak_equity == pytest.approx(10957.0)
    drawdown = (10957.0 - history) / 10957.0 * 100.0
    assert status["drawdown_pct"] == pytest.approx(drawdown, abs=0.01)
    assert status["drawdown_pct"] > 0
