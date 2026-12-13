"""The desk's 15% brake runs in probation and still works after a restart."""

from datetime import datetime, timezone

from core.hyperliquid_desk import STAKE_TOP_UPS, HyperliquidDesk
from core.hyperliquid_research import maybe_run
from core.portfolio_guard import PortfolioGuard
from core.state_store import StateStore


def _desk(store=None, guard=None):
    desk = HyperliquidDesk(lambda: store if store is not None else StateStore.local(), guard or PortfolioGuard())
    # These cases set cash by hand. The stake top-up is already booked.
    desk.deposits = [dict(row) for row in STAKE_TOP_UPS]
    return desk


def test_probation_cannot_lift_a_drawdown_pause():
    guard = PortfolioGuard()
    desk = _desk(guard=guard)
    desk.probation = True
    desk.brake_baseline = 1000
    desk.brake_baseline_set_at = "2026-12-01T00:00:00Z"
    desk.cash = 833.39
    now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
    desk.on_market({"BTC": {"mid": 100, "funding": 0}}, {"BTC": []}, now)
    assert desk.risk_paused is True
    assert desk.mode == "paused"
    assert "hyperliquid" in guard.paused_bots
    assert desk.pause_level == 850
    assert "BTC" not in desk.positions

    desk.apply_research_mode("probation")
    assert desk.probation is True
    assert desk.risk_paused is True
    assert desk.mode == "paused"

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
        result = maybe_run(desk, datetime(2026, 12, 6, 2, tzinfo=timezone.utc), {})
    finally:
        research.select_variant = original
    assert result["mode"] == "probation"
    assert desk.probation is True
    assert desk.risk_paused is True
    assert desk.mode == "paused"


def test_pause_and_baseline_survive_a_restart(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "desk.db"))
    desk = _desk(store)
    now = datetime(2026, 12, 5, 12, 21, tzinfo=timezone.utc)
    desk.cash = 833.39
    desk._sync_guard({}, now)
    assert desk.risk_paused is False
    assert desk.brake_baseline == 833.39
    assert desk.brake_baseline_set_at == "2026-12-05T12:21:00Z"
    assert desk.pause_level == 708.38
    page = desk.status()
    assert page["initial"] == 1000
    assert page["brake_baseline"] == 833.39
    assert page["brake_baseline_set_at"] == "2026-12-05T12:21:00Z"
    assert page["paused"] is False

    restarted = HyperliquidDesk(lambda: store, PortfolioGuard())
    restarted.load()
    assert restarted.brake_baseline == 833.39
    assert restarted.brake_baseline_set_at == "2026-12-05T12:21:00Z"
    restarted.cash = 700
    restarted._sync_guard({}, now)
    assert restarted.risk_paused is True
    assert restarted.mode == "paused"
    assert "hyperliquid" in restarted.guard.paused_bots
    assert restarted.status()["paused"] is True
    assert restarted.status()["pause_level"] == 708.38

    held = HyperliquidDesk(lambda: store, PortfolioGuard())
    held.load()
    assert held.risk_paused is True
    assert held.brake_baseline == 833.39
    store.close()
