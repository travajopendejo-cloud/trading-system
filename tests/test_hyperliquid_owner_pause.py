"""The owner's Hyperliquid pause banks open paper profit and survives a restart."""

from datetime import datetime, timezone

import pytest

from core.config import load_global_config
from core.hyperliquid_desk import TAKER_FEE, HyperliquidDesk
from core.hyperliquid_research import maybe_run
from core.orchestrator import Orchestrator
from core.portfolio_guard import PortfolioGuard
from core.risk import RiskManager
from core.state_store import StateStore


NOW = datetime(2027, 1, 1, 18, 0, tzinfo=timezone.utc)
QUOTES = {
    "BTC": {"mid": 49000.0, "funding": 0.0},
    "ETH": {"mid": 1600.0, "funding": 0.0},
    "SOL": {"mid": 61.0, "funding": 0.0},
    "HYPE": {"mid": 73.0, "funding": 0.0},
}


def _position(entry, notional, mark_stop):
    return {
        "side": "long",
        "signal": "mean_reversion",
        "entry": entry,
        "notional": notional,
        "stop": mark_stop,
        "stop_pct": 0.03,
        "leverage": 0.25,
        "opened_at": NOW,
        "funded_at": NOW,
    }


def _open_desk(store, guard=None):
    desk = HyperliquidDesk(lambda: store, guard or PortfolioGuard())
    desk.deposits = [{"id": "2026-12-13-top-up", "amount": 4000.0, "at": "2026-12-13T18:00:00Z"}]
    desk.cash = 4792.79
    desk.long_realized = -207.21
    desk.probation = True
    desk.brake_baseline = 4520.0
    desk.brake_baseline_set_at = "2026-12-05T12:28:49Z"
    desk.positions = {
        "BTC": _position(42042.705, 209.89, 40781.42),
        "HYPE": _position(55.9335, 205.26, 54.255495),
        "SOL": _position(53.8255, 200.67, 52.210735),
        "ETH": _position(1296.545, 200.85, 1257.64865),
    }
    desk.last_quotes = {coin: dict(row) for coin, row in QUOTES.items()}
    return desk


def test_owner_pause_closes_positions_through_the_paper_path_and_survives_restart(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "desk.db"))
    guard = PortfolioGuard()
    desk = _open_desk(store, guard)
    before = desk.mark_equity(QUOTES)
    desk.apply_owner_pause_decision()
    assert desk.owner_paused is True
    assert desk.mode == "paused"
    assert desk.status(QUOTES)["paused"] is True

    desk.on_market(QUOTES, {coin: [] for coin in QUOTES}, NOW)
    assert desk.positions == {}
    assert desk.owner_paused is True
    closes = [row for row in store.trade_events() if row.get("action") == "close"]
    assert {row["symbol"] for row in closes} == {"BTC", "ETH", "SOL", "HYPE"}
    assert all(row["reason"] == "pause" for row in closes)
    banked = 0.0
    for row in closes:
        coin = row["symbol"]
        entry = {"BTC": 42042.705, "HYPE": 55.9335, "SOL": 53.8255, "ETH": 1296.545}[coin]
        notional = {"BTC": 209.89, "HYPE": 205.26, "SOL": 200.67, "ETH": 200.85}[coin]
        expected = notional * (QUOTES[coin]["mid"] - entry) / entry - notional * TAKER_FEE
        assert row["price"] == pytest.approx(QUOTES[coin]["mid"])
        assert row["realized_pnl"] == pytest.approx(expected, abs=0.0001)
        banked += float(row["realized_pnl"])
    assert desk.cash == pytest.approx(before - sum(float(row["notional_usd"]) * TAKER_FEE for row in closes), abs=0.02)
    assert desk.mark_equity(QUOTES) == pytest.approx(desk.cash)
    assert banked > 0

    # Research may return the book to probation. The owner pause stays.
    desk.apply_research_mode("probation")
    assert desk.probation is True
    assert desk.owner_paused is True
    assert desk.mode == "paused"
    desk.on_market(QUOTES, {coin: [{"h": 1, "l": 1, "c": 1, "t": i} for i in range(30)] for coin in QUOTES}, NOW)
    assert desk.positions == {}

    restarted = HyperliquidDesk(lambda: store, PortfolioGuard())
    restarted.load()
    assert restarted.owner_paused is True
    assert restarted.mode == "paused"
    assert restarted.positions == {}
    assert restarted.status()["paused"] is True
    restarted.on_market(QUOTES, {coin: [{"h": 100, "l": 90, "c": 100, "t": i} for i in range(40)] for coin in QUOTES}, NOW)
    assert restarted.positions == {}
    store.close()


def test_startup_research_cannot_clear_the_owner_pause(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "research.db"))
    store.save_blob(
        "hyperliquid_research",
        {
            "day": "2026-12-03",
            "current_passed": False,
            "rows": [{"trades": 11, "reason": "fewer than 30 trades", "params": {}}],
            "current": {},
        },
    )
    desk = _open_desk(store)
    desk.apply_owner_pause_decision()
    desk._persist()

    restarted = HyperliquidDesk(lambda: store, PortfolioGuard())
    restarted.load()
    assert restarted.research_paused is False
    assert restarted.probation is True
    assert restarted.owner_paused is True
    assert restarted.mode == "paused"
    assert restarted.status()["paused"] is True

    def failed(candles, current):
        return {
            "rows": [{"passed": False, "reason": "fewer than 30 trades", "holdout_return": -0.1}],
            "current": current,
            "chosen": current,
            "switched": False,
            "current_passed": False,
        }

    import core.hyperliquid_research as research

    original = research.select_variant
    research.select_variant = failed
    try:
        result = maybe_run(restarted, datetime(2027, 1, 2, 2, tzinfo=timezone.utc), {})
    finally:
        research.select_variant = original
    assert result["mode"] == "probation"
    assert restarted.owner_paused is True
    assert restarted.mode == "paused"
    store.close()


def test_headline_equity_reconciles_after_the_pause_closes_positions(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.orchestrator.live_quote",
        lambda symbol: {"price": None, "stale": True, "price_age_seconds": None, "source": None},
    )
    store = StateStore.sqlite(str(tmp_path / "equity.db"))
    store.append_trade_events(
        [
            {
                "event_key": "ensemble|btc|close",
                "recorded_at": "2026-12-06T00:00:00Z",
                "bot": "ensemble_trend",
                "symbol": "BTCUSDT",
                "side": "long",
                "action": "close",
                "amount": 0.01,
                "price": 90000,
                "notional_usd": 900,
                "realized_pnl": 1.11,
                "reason": "test",
                "backfilled": False,
                "pnl_basis": "entry",
            },
            {
                "event_key": "meme|pepe|close",
                "recorded_at": "2026-12-07T01:00:00Z",
                "bot": "meme_sniper",
                "symbol": "PEPE",
                "side": "long",
                "action": "close",
                "amount": 10,
                "price": 1.2,
                "notional_usd": 12,
                "realized_pnl": 2.22,
                "reason": "2x",
                "backfilled": False,
            },
        ]
    )
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.store = store
    orchestrator.risk = RiskManager(initial_equity=10_000)
    orchestrator.risk.peak_equity = 10957.0
    orchestrator.guard.peak = 10957.0
    orchestrator.guard.equity = 10500.0
    desk = orchestrator.hyperliquid
    opened = _open_desk(store, orchestrator.guard)
    desk.cash = opened.cash
    desk.long_realized = opened.long_realized
    desk.deposits = opened.deposits
    desk.probation = True
    desk.brake_baseline = opened.brake_baseline
    desk.brake_baseline_set_at = opened.brake_baseline_set_at
    desk.positions = opened.positions
    desk.last_quotes = opened.last_quotes
    desk.apply_owner_pause_decision()
    desk.on_market(QUOTES, None, NOW)

    status = orchestrator.get_status()
    page = orchestrator.get_performance()
    closes = [
        row
        for row in store.trade_events()
        if row.get("action") in ("close", "reduce") and row.get("realized_pnl") is not None
    ]
    other = sum(float(row["realized_pnl"]) for row in closes if row.get("bot") != "hyperliquid")
    desk_closes = [row for row in closes if row.get("bot") == "hyperliquid"]
    assert len(desk_closes) == 4
    assert all(row["reason"] == "pause" for row in desk_closes)
    # Close rows carry the exit result. Entry fees were booked when the longs opened,
    # so the desk result is the close rows plus those fees, which is cash minus the stake.
    history = 10_000 + other + (desk.mark_equity() - desk.contributed)
    assert status["hyperliquid"]["paused"] is True
    assert status["hyperliquid"]["positions"] == []
    assert status["hyperliquid"]["mode"] == "paused"
    assert desk.deposited == 4000
    assert desk.contributed == 5000
    assert status["equity"] == pytest.approx(history, abs=0.005)
    assert status["equity"] + desk.deposited == pytest.approx(history + 4000, abs=0.005)
    assert status["equity"] == pytest.approx(page["portfolio"]["equity"], abs=0.005)
    assert orchestrator.guard.peak == pytest.approx(10957.0)
    assert "hyperliquid" in orchestrator.guard.paused_bots

    restarted = Orchestrator(load_global_config("config/global.yaml"))
    restarted.store = store
    restarted.risk = RiskManager(initial_equity=10_000)
    restarted.guard.peak = 10957.0
    restarted.hyperliquid.load()
    again = restarted.get_status()
    assert restarted.hyperliquid.owner_paused is True
    assert again["hyperliquid"]["paused"] is True
    assert again["hyperliquid"]["positions"] == []
    assert again["equity"] == pytest.approx(status["equity"], abs=0.01)
    store.close()
