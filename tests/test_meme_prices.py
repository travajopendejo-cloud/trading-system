"""Bogus meme prices must not become profit, equity, or a fake drawdown."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import pytest

from core.config import load_global_config
from core.orchestrator import OWNER_APPROVED_PEAK
from core.meme_price_fix import (
    candle_close_at,
    choose_drawdown_peak,
    corrected_account_points,
    equity_peak_from_history,
    exit_economics,
    fake_pnl_through,
    migrate_meme_prices,
)
from core.orchestrator import Orchestrator
from core.risk import RiskManager
from core.state_store import StateStore
from meme_sniper.core.constants import USDC, WSOL
from meme_sniper.core.discovery import TokenDiscovery
from meme_sniper.core.parsers import choose_price_pair
from meme_sniper.core.settings import load_sniper_config
from meme_sniper.core.sniper import MemeSniper
from tests.test_meme_sniper import MINT, safe_token


PAIR = "AfrddTGYwCVEQB1gxCAhR8i48o6qtxYqksdVkeLudEhg"
OTHER_MINT = "6mNyiGNer9sdgCcdpMQFb3DtFVqdu1KptufwSwetN4AL"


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
        "notional_usd": round(amount * price, 2),
        "realized_pnl": pnl,
        "reason": reason,
        "backfilled": False,
    }


def test_a_price_jump_over_20x_is_logged_and_not_traded(caplog):
    sniper = MemeSniper(load_sniper_config())
    sniper.risk.capital = 200
    sniper.executor.cost_rate = 0
    sniper.scanner_cost_rate = 0
    token = safe_token(price=0.05, symbol="STONK")
    token.pair_address = PAIR
    token.address = MINT
    opened = sniper.open_scanner_trade(token)
    assert opened is not None
    assert opened.token_address == MINT
    assert opened.pair_address == PAIR
    cash = sniper.risk.capital

    with caplog.at_level(logging.WARNING):
        assert sniper.check_position(opened.key, 24.39) is None
    assert opened.key in sniper.risk.positions
    assert sniper.risk.closed_trades == []
    assert sniper.risk.capital == pytest.approx(cash)
    assert any("STONK" in rec.message and "ignored" in rec.message for rec in caplog.records)

    # Exactly 20x is still a real mark. One cent past that is not.
    assert sniper.check_position(opened.key, opened.entry_price * 20) == "2x"
    assert sniper.risk.positions[opened.key].amount < opened.original_amount

    other = safe_token(price=0.05, symbol="CLAUDIA")
    other.address = MINT[:-1] + "Z"
    other.pair_address = "claudia-pair"
    second = sniper.open_scanner_trade(other)
    assert second is not None
    assert sniper.check_position(second.key, second.entry_price * 20.01) is None
    assert second.key in sniper.risk.positions

    # A full exit pays the same fee and slippage as a partial.
    sniper.executor.cost_rate = 0.02
    sniper._exit_all(second.key, 0.10, "3x", second.entry_time)
    assert sniper.risk.closed_trades[-1].exit_price == pytest.approx(0.10 * 0.98)


def test_marks_use_the_entry_pair_not_another_coin_with_the_same_ticker():
    colliding = {
        "chainId": "solana",
        "pairAddress": "8NBa3yttq3WHaGY7NgWpVTwPF8Bw3W3NDiV57zwnurym",
        "priceUsd": "24.39",
        "liquidity": {"usd": 161_000_000},
        "baseToken": {"address": OTHER_MINT, "symbol": "STONK"},
        "quoteToken": {"address": USDC, "symbol": "USDC"},
    }
    real = {
        "chainId": "solana",
        "pairAddress": PAIR,
        "priceUsd": "0.051",
        "liquidity": {"usd": 1_000},
        "baseToken": {"address": MINT, "symbol": "STONK"},
        "quoteToken": {"address": WSOL, "symbol": "SOL"},
    }
    quote_side = {
        "chainId": "solana",
        "pairAddress": "quote-side",
        "priceUsd": "58",
        "liquidity": {"usd": 9_000_000},
        "baseToken": {"address": WSOL, "symbol": "SOL"},
        "quoteToken": {"address": MINT, "symbol": "STONK"},
    }
    pairs = [colliding, quote_side, real]
    chosen = choose_price_pair(pairs, MINT)
    assert chosen["pairAddress"] == PAIR
    assert float(chosen["priceUsd"]) == pytest.approx(0.051)
    pinned = choose_price_pair(pairs, MINT, pair_address=PAIR)
    assert pinned["pairAddress"] == PAIR

    class Http:
        def __init__(self):
            self.urls = []

        async def get_json(self, url):
            self.urls.append(url)
            if "/pairs/" in url:
                return {"pairs": [real]}
            return {"pairs": pairs}

    http = Http()
    price = asyncio.run(TokenDiscovery(http).price_usd(MINT, PAIR))
    assert price == pytest.approx(0.051)
    assert any("/pairs/solana/" in url and PAIR in url for url in http.urls)
    assert not any("search?q=STONK" in url or "search?q=" + MINT in url for url in http.urls)


def test_bogus_meme_exits_are_repriced_once_and_cash_follows(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    stonk_amount = 246.18123666
    claudia_amount = 845.16565247
    stonk_entry = 0.0507756
    claudia_entry = 0.01479
    store.append_trade_events(
        [
            _event(
                "open|meme_sniper|STONK|long|0.0507756",
                "2026-12-07T09:10:45Z",
                "meme_sniper",
                "STONK",
                "open",
                stonk_amount * 2,
                stonk_entry,
                None,
            ),
            _event(
                "meme_sniper|stonk-reduce",
                "2026-12-08T02:57:37Z",
                "meme_sniper",
                "STONK",
                "reduce",
                stonk_amount,
                23.9022,
                5871.77,
                "2x",
            ),
            _event(
                "meme_sniper|stonk-close",
                "2026-12-08T03:02:44Z",
                "meme_sniper",
                "STONK",
                "close",
                stonk_amount,
                24.39,
                5991.86,
                "3x",
            ),
            _event(
                "open|meme_sniper|CLAUDIA|long|0.01479",
                "2026-12-08T18:22:57Z",
                "meme_sniper",
                "CLAUDIA",
                "open",
                claudia_amount * 2,
                claudia_entry,
                None,
            ),
            _event(
                "meme_sniper|claudia-close",
                "2026-12-08T19:43:52Z",
                "meme_sniper",
                "CLAUDIA",
                "close",
                claudia_amount,
                7.5,
                6326.24,
                "3x",
            ),
            _event(
                "open|meme_sniper|Pois|long|0.00199818",
                "2026-12-04T19:44:19Z",
                "meme_sniper",
                "Pois",
                "open",
                100,
                0.00199818,
                None,
            ),
            _event(
                "meme_sniper|pois-close",
                "2026-12-04T22:54:48Z",
                "meme_sniper",
                "Pois",
                "close",
                100,
                0.0009715,
                -0.10,
                "stop-out",
            ),
        ]
    )
    old_pnls = 5871.77 + 5991.86 + 6326.24 - 0.10
    store.save_blob(
        "meme_sniper",
        {
            "risk": {
                "capital": round(200 + old_pnls, 2),
                "daily_pnl": 0.0,
                "daily_reset": "2026-12-11",
                "positions": [],
                "closed_trades": [
                    {
                        "symbol": "STONK",
                        "amount": stonk_amount,
                        "entry_price": stonk_entry,
                        "exit_price": 23.9022,
                        "pnl": 5871.77,
                        "reason": "2x",
                        "opened_at": "2026-12-07T09:10:45+00:00",
                        "closed_at": "2026-12-08T02:57:37+00:00",
                        "token_address": MINT,
                        "pair_address": PAIR,
                    },
                    {
                        "symbol": "STONK",
                        "amount": stonk_amount,
                        "entry_price": stonk_entry,
                        "exit_price": 24.39,
                        "pnl": 5991.86,
                        "reason": "3x",
                        "opened_at": "2026-12-07T09:10:45+00:00",
                        "closed_at": "2026-12-08T03:02:44+00:00",
                        "token_address": MINT,
                        "pair_address": PAIR,
                    },
                    {
                        "symbol": "CLAUDIA",
                        "amount": claudia_amount,
                        "entry_price": claudia_entry,
                        "exit_price": 7.5,
                        "pnl": 6326.24,
                        "reason": "3x",
                        "opened_at": "2026-12-08T18:22:57+00:00",
                        "closed_at": "2026-12-08T19:43:52+00:00",
                        "token_address": "",
                        "pair_address": "",
                    },
                ],
            }
        },
    )
    store.save_blob("peter_calls", {"equity": 1000, "peak": 1000})

    def quote(mint, pair, when, reference):
        assert mint == MINT
        assert pair == PAIR
        assert reference < 1
        # The two STONK exits were five minutes apart. Each gets its own close.
        if when.hour == 2:
            return 0.05101792031234064
        return 0.051027943649062255

    assert migrate_meme_prices(store, quote_at=quote, cost_rate=0.02) == 3
    rows = {row["event_key"]: row for row in store.trade_events()}
    reduce_fix = exit_economics(stonk_entry, stonk_amount, 0.05101792031234064, 0.02)
    close_fix = exit_economics(stonk_entry, stonk_amount, 0.051027943649062255, 0.02)
    # No candle for CLAUDIA, so the exit is the last sane mark minus the normal sell cost.
    claudia_fix = exit_economics(claudia_entry, claudia_amount, claudia_entry, 0.02)
    assert rows["meme_sniper|stonk-reduce"]["price"] == reduce_fix["price"]
    assert rows["meme_sniper|stonk-reduce"]["realized_pnl"] == reduce_fix["realized_pnl"]
    assert rows["meme_sniper|stonk-close"]["realized_pnl"] == close_fix["realized_pnl"]
    assert rows["meme_sniper|claudia-close"]["price"] == claudia_fix["price"]
    assert rows["meme_sniper|claudia-close"]["realized_pnl"] == claudia_fix["realized_pnl"]
    assert rows["meme_sniper|pois-close"]["price"] == pytest.approx(0.0009715)
    assert rows["meme_sniper|pois-close"]["realized_pnl"] == pytest.approx(-0.10)
    assert abs(reduce_fix["realized_pnl"]) < 20
    assert abs(close_fix["realized_pnl"]) < 20
    assert claudia_fix["realized_pnl"] < 0

    delta = (
        reduce_fix["realized_pnl"]
        - 5871.77
        + close_fix["realized_pnl"]
        - 5991.86
        + claudia_fix["realized_pnl"]
        - 6326.24
    )
    risk = store.load_blob("meme_sniper")["risk"]
    assert risk["capital"] == pytest.approx(round(200 + old_pnls + delta, 2), abs=0.001)
    assert risk["daily_pnl"] == pytest.approx(0.0)
    closes = { (row["symbol"], row["reason"]): row for row in risk["closed_trades"] }
    assert closes[("STONK", "2x")]["exit_price"] == reduce_fix["price"]
    assert closes[("STONK", "2x")]["pnl"] == reduce_fix["realized_pnl"]
    assert closes[("CLAUDIA", "3x")]["pnl"] == claudia_fix["realized_pnl"]
    assert store.load_blob("peter_calls") == {"equity": 1000, "peak": 1000}

    assert migrate_meme_prices(store, quote_at=quote, cost_rate=0.02) == 0
    again = {row["event_key"]: row for row in store.trade_events()}
    assert again["meme_sniper|stonk-close"]["realized_pnl"] == close_fix["realized_pnl"]
    assert store.load_blob("meme_sniper")["risk"]["capital"] == risk["capital"]
    store.close()


def test_a_candle_close_is_the_bar_that_contains_the_fill():
    rows = [
        [1_796_698_800, 0.05, 0.052, 0.05, 0.05102, 10],
        [1_796_698_500, 0.05, 0.052, 0.05, 0.05090, 10],
    ]
    assert candle_close_at(rows, 1_796_698_964) == pytest.approx(0.05102)
    assert candle_close_at(rows, 1_796_698_600) == pytest.approx(0.05090)
    assert candle_close_at(rows, 1_796_000_000) is None


def test_headline_equity_matches_the_trade_history_to_the_cent():
    store = StateStore.local()
    store.append_trade_events(
        [
            _event("ensemble|btc|close", "2026-12-06T00:00:00Z", "ensemble_trend", "BTCUSDT", "close", 0.01, 90000, 1.11),
            _event("open|meme|PEPE", "2026-12-07T00:00:00Z", "meme_sniper", "PEPE", "open", 10, 1.0, None),
            _event("meme|pepe|close", "2026-12-07T01:00:00Z", "meme_sniper", "PEPE", "close", 10, 1.2, 2.22, "2x"),
            _event("swing|sol|reduce", "2026-12-08T00:00:00Z", "swing", "SOLUSDT", "reduce", 1, 140, -0.33),
        ]
    )
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store = store
    status = orchestrator.get_status()
    page = orchestrator.get_performance()
    expected = 10_000 + 1.11 + 2.22 - 0.33
    assert status["equity"] == pytest.approx(page["portfolio"]["equity"], abs=0.005)
    assert status["equity"] == pytest.approx(expected, abs=0.01)
    assert page["portfolio"]["equity"] == pytest.approx(expected, abs=0.01)


def test_a_fake_meme_peak_does_not_send_the_guard_to_cash(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "peak.db"))
    store.append_trade_events(
        [
            _event("ensemble|up", "2026-12-01T00:00:00Z", "ensemble_trend", "ETHUSDT", "close", 1, 100, 600.0),
            _event("open|meme|STONK", "2026-12-02T00:00:00Z", "meme_sniper", "STONK", "open", 100, 0.05, None),
            _event("meme|stonk|close", "2026-12-03T00:00:00Z", "meme_sniper", "STONK", "close", 100, 24.39, 2434.0, "3x"),
            _event("ensemble|down", "2026-12-04T00:00:00Z", "ensemble_trend", "ETHUSDT", "reduce", 1, 90, -100.0),
        ]
    )
    store.save_blob(
        "meme_sniper",
        {
            "risk": {
                "capital": 200 + 2434.0,
                "daily_pnl": 0.0,
                "daily_reset": "2026-12-11",
                "positions": [],
                "closed_trades": [
                    {
                        "symbol": "STONK",
                        "amount": 100,
                        "entry_price": 0.05,
                        "exit_price": 24.39,
                        "pnl": 2434.0,
                        "reason": "3x",
                        "opened_at": "2026-12-02T00:00:00+00:00",
                        "closed_at": "2026-12-03T00:00:00+00:00",
                        "token_address": MINT,
                        "pair_address": PAIR,
                    }
                ],
            }
        },
    )

    def quote(mint, pair, when, reference):
        return 0.051

    migrate_meme_prices(store, quote_at=quote, cost_rate=0.02)
    corrected = next(row for row in store.trade_events() if row["event_key"] == "meme|stonk|close")
    fake = 2434.0 - float(corrected["realized_pnl"])
    # A real mark from before the bad fill, and a later mark that still contains it.
    store.record_equity("account", 10956, "2026-12-01T12:00:00Z")
    store.record_equity("account", 10_500 + fake, "2026-12-04T12:00:00Z")
    store.record_equity("meme_sniper", 20_000, "2026-12-04T12:00:00Z")
    store.record_equity("ensemble_trend", 8600, "2026-12-01T12:00:00Z")
    # Today's open was taken while the fake profit was still in the book.
    inflated_open = 10_000 + 600.0 + 2434.0 - 100.0
    store.save_blob(
        "daily_baseline",
        {"day": datetime.now(timezone.utc).date().isoformat(), "open_equity": inflated_open, "trade_log_basis": True},
    )
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store = store
    orchestrator.risk = RiskManager(10_000)
    orchestrator.risk.peak_equity = 34903
    orchestrator.guard.peak = 34903
    orchestrator.guard.equity = 10500
    assert orchestrator.guard.state == "cash"
    assert orchestrator.guard.exposure_scale() == 0.0

    status = orchestrator.get_status()
    equity = status["equity"]
    peak = orchestrator.guard.peak
    # The Dec 1 snapshot is $10,956. The owner-approved 7 Dec peak then raises it to $10,957.
    # The sniper's own cash and the trend bot's slice are not the account.
    assert peak == pytest.approx(10957.00, abs=0.02)
    assert (peak - equity) / peak == pytest.approx(-orchestrator.guard.portfolio_drawdown() / 100, abs=1e-9)
    assert status["drawdown_pct"] == pytest.approx((peak - equity) / peak * 100, abs=0.01)
    assert orchestrator.guard.state == "normal"
    assert orchestrator.guard.exposure_scale() == 1.0
    assert status["risk_guard"]["scale"] == 1.0
    assert status["risk_guard"]["state"] == "normal"
    assert orchestrator.risk.peak_equity == pytest.approx(peak, abs=0.02)
    again = orchestrator.get_status()
    assert orchestrator.guard.peak == pytest.approx(peak, abs=0.02)
    assert again["equity"] == pytest.approx(equity, abs=0.01)
    opened = store.load_blob("daily_baseline")["open_equity"]
    assert opened == pytest.approx(inflated_open + corrected["realized_pnl"] - 2434.0, abs=0.02)
    assert status["daily_pnl"] == pytest.approx(status["equity"] - opened, abs=0.05)
    assert status["daily_pnl"] > -50
    assert status["halted"] is False
    store.close()


def test_owner_peak_override_applies_once_and_never_lowers():
    """The 7 Dec 2026 dashboard peak is $10,957. It raises the mark once and never cuts it."""
    store = StateStore.local()
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store = store
    orchestrator.risk = RiskManager(10_000)
    orchestrator.guard.peak = 10759
    orchestrator.guard.equity = 10551
    orchestrator.risk.peak_equity = 10759
    store.save_blob("equity_peak_basis", {"version": 3, "peak": 10759})

    orchestrator._rebase_meme_peak(10551)
    assert orchestrator.guard.peak == OWNER_APPROVED_PEAK
    assert orchestrator.risk.peak_equity == OWNER_APPROVED_PEAK
    saved = store.load_blob("equity_peak_basis")
    assert saved["owner_peak_applied"] is True
    assert saved["owner_peak"] == 10957.00
    assert "7 Dec 2026" in saved["owner_peak_source"]
    assert "10,551" in saved["owner_peak_source"]
    orchestrator.guard.equity = 10551
    assert (orchestrator.guard.peak - 10551) / orchestrator.guard.peak == pytest.approx(
        -orchestrator.guard.portfolio_drawdown() / 100
    )

    # Applied once: a later call does not pull a newer high back down to $10,957.
    orchestrator.guard.peak = 12000
    orchestrator.risk.peak_equity = 12000
    orchestrator._rebase_meme_peak(10551)
    assert orchestrator.guard.peak == 12000
    assert orchestrator.risk.peak_equity == 12000

    fresh = Orchestrator(load_global_config("config/global.yaml"))
    fresh.store = StateStore.local()
    fresh.risk = RiskManager(10_000)
    fresh.guard.peak = 12000
    fresh.risk.peak_equity = 12000
    fresh.store.save_blob("equity_peak_basis", {"version": 3, "peak": 12000})
    fresh._rebase_meme_peak(10551)
    assert fresh.guard.peak == 12000
    assert fresh.risk.peak_equity == 12000
    assert fresh.store.load_blob("equity_peak_basis")["owner_peak_applied"] is True


def test_the_peak_is_the_max_of_the_corrected_history_and_drawdown_uses_it():
    """A high from before the bad fills stays. Later points lose only the fake profit."""
    corrections = [
        {
            "recorded_at": "2026-12-08T03:02:44Z",
            "original_pnl": 5991.86,
            "corrected": {"realized_pnl": -0.19},
        },
        {
            "recorded_at": "2026-12-08T19:43:52Z",
            "original_pnl": 6326.24,
            "corrected": {"realized_pnl": -0.25},
        },
    ]
    early = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
    midday = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    late = datetime(2026, 12, 8, 20, tzinfo=timezone.utc)
    assert fake_pnl_through(corrections, early) == 0
    assert fake_pnl_through(corrections, midday) == pytest.approx(5991.86 - -0.19)
    assert fake_pnl_through(corrections, late) == pytest.approx((5991.86 - -0.19) + (6326.24 - -0.25))

    events = [
        _event("trend|btc", "2026-12-07T00:00:00Z", "ensemble_trend", "BTCUSDT", "close", 1, 100, 437.28),
    ]
    realized = equity_peak_from_history(events, 10_000)
    assert realized == pytest.approx(10437.28)
    first_fake = 5991.86 - -0.19
    both_fake = first_fake + (6326.24 - -0.25)
    snapshots = [
        {"scope": "account", "equity": 10956.0, "recorded_at": "2026-12-07T15:00:00Z"},
        {"scope": "account", "equity": 10956.0 + first_fake, "recorded_at": "2026-12-08T12:00:00Z"},
        {"scope": "account", "equity": 10506.66 + both_fake, "recorded_at": "2026-12-08T20:00:00Z"},
        {"scope": "meme_sniper", "equity": 24576.0, "recorded_at": "2026-12-08T20:00:00Z"},
        {"scope": "ensemble_trend", "equity": 8600.0, "recorded_at": "2026-12-07T15:00:00Z"},
    ]
    points = corrected_account_points(events, 10_000, snapshots, [], corrections, current_equity=10506.66)
    peak = max(points)
    assert peak == pytest.approx(10956.0)
    equity = 10506.66
    assert (peak - equity) / peak == pytest.approx((10956.0 - equity) / 10956.0)

    # A stored real high above that snapshot is kept. The $34,903 meme high is not.
    assert choose_drawdown_peak(peak, [10956.0, 11200.0], both_fake) == pytest.approx(11200.0)
    assert choose_drawdown_peak(peak, [34903.0], both_fake) == pytest.approx(10956.0)
    assert choose_drawdown_peak(peak, [10506.66], both_fake) == pytest.approx(10956.0)
