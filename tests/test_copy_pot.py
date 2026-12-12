"""Paper copy pot. Mocked fills only. It must not move the main account."""

from __future__ import annotations

import pytest

from core.config import load_global_config
from core.copy_pot import CopyPot, is_stock_perp, scale_factor
from core.orchestrator import Orchestrator
from core.state_store import StateStore


def _config(**overrides):
    config = {
        "wallet": "0xccf135ab352d561a15eb7be2a243cc4fcb7f0ab1",
        "dex": "xyz",
        "pot_usd": 1000.0,
        "fixed_scale": None,
        "max_leverage": 5.0,
        "name_cap_pct": 0.20,
        "max_drawdown_pct": 0.30,
        "taker_fee": 0.00045,
    }
    config.update(overrides)
    return config


def _fill(coin, side, price, size, tid, when=1_000):
    return {
        "coin": coin,
        "side": side,
        "px": str(price),
        "sz": str(size),
        "time": when,
        "hash": "0xabc",
        "tid": tid,
    }


def _pot(store=None, **overrides):
    pot = CopyPot(lambda: store or StateStore.local(), _config(**overrides))
    pot.started_at_ms = 0
    pot._loaded = True
    return pot


def test_equity_matches_the_copied_fills_to_the_cent():
    pot = _pot()
    pot.ingest(
        [
            _fill("xyz:NVDA", "B", 100, 1, 1),
            _fill("xyz:NVDA", "A", 110, 0.4, 2),
        ],
        1000,
        {"xyz:NVDA": 130},
    )
    replay = pot.budget + sum(row["realized"] for row in pot.fills) - sum(row["fee"] for row in pot.fills) + pot.unrealized()
    assert pot.equity() == pytest.approx(replay, abs=0.001)
    assert round(pot.equity(), 2) == round(replay, 2)
    # Still long 0.6 at 100, marked at 130.
    assert pot.unrealized() == pytest.approx(0.6 * 30, abs=0.001)
    assert pot.realized == pytest.approx(0.4 * 10, abs=0.001)
    assert pot.status()["recent_fills"][-1]["symbol"] == "NVDA"


def test_the_same_fill_is_copied_once_and_old_fills_are_ignored():
    pot = _pot()
    pot.started_at_ms = 5_000
    fill = _fill("xyz:MU", "B", 50, 2, 7, when=6_000)
    assert pot.ingest([fill, dict(fill), _fill("xyz:MU", "B", 50, 2, 8, when=1_000), _fill("BTC", "B", 50, 2, 9, when=6_000)], 1000) == 1
    assert pot.positions["xyz:MU"]["qty"] == pytest.approx(2)
    assert len(pot.fills) == 1
    assert is_stock_perp("xyz:SPCX")
    assert not is_stock_perp("BTC")


def test_leverage_and_one_name_are_capped():
    assert scale_factor(1000, 432_841.49, None) == pytest.approx(1000 / 432_841.49)
    assert scale_factor(1000, 432_841.49, 0.01) == 0.01

    named = _pot()
    named.ingest([_fill("xyz:NVDA", "B", 100, 100, 1)], 1000)
    # Scaled notional would be $10,000. One name stops at 20% of the $1,000 pot.
    assert abs(named.positions["xyz:NVDA"]["qty"]) * 100 == pytest.approx(200)

    levered = _pot(name_cap_pct=10)
    levered.ingest([_fill("xyz:NVDA", "B", 100, 100, 1)], 1000)
    # The name cap is loose, so the 5x book cap stops the fill at $5,000.
    assert abs(levered.positions["xyz:NVDA"]["qty"]) * 100 == pytest.approx(5000)


def test_a_thirty_percent_drawdown_blocks_new_copies_and_still_allows_closes():
    pot = _pot()
    pot.ingest(
        [
            _fill("xyz:AVGO", "B", 100, 2, 1),
            _fill("xyz:GOOGL", "B", 100, 2, 2),
        ],
        1000,
    )
    pot.marks["xyz:AVGO"] = 10
    pot.marks["xyz:GOOGL"] = 10
    assert pot.drawdown_pct() >= 30
    assert pot.brake_on()
    pot.ingest([_fill("xyz:SPCX", "B", 100, 2, 3)], 1000)
    assert "xyz:SPCX" not in pot.positions
    pot.ingest([_fill("xyz:AVGO", "A", 10, 2, 4)], 1000)
    assert "xyz:AVGO" not in pot.positions
    assert pot.equity() == pytest.approx(
        pot.budget + sum(row["realized"] for row in pot.fills) - sum(row["fee"] for row in pot.fills) + pot.unrealized(),
        abs=0.001,
    )


def test_the_main_account_does_not_move_when_the_copy_pot_trades():
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    before = orchestrator.get_status()
    peak = orchestrator.guard.peak
    orchestrator.copy_pot.started_at_ms = 0
    orchestrator.copy_pot._loaded = True
    orchestrator.copy_pot.ingest([_fill("xyz:NVDA", "B", 100, 1, 1)], 100_000, {"xyz:NVDA": 110})
    after = orchestrator.get_status()
    assert after["equity"] == pytest.approx(before["equity"], abs=0.01)
    assert after["equity"] == pytest.approx(orchestrator.get_performance()["portfolio"]["equity"], abs=0.01)
    assert orchestrator.guard.peak == peak
    card = after["copy_pot"]
    assert card["budget"] == 1000
    assert card["equity"] != before["equity"]
    assert len(card["recent_fills"]) <= 10
    assert "fills" not in card
    assert len(orchestrator.get_copy_pot()["fills"]) == 1
