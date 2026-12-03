"""Nightly research gates. No network."""

from datetime import datetime, timezone

from core.hyperliquid_desk import HyperliquidDesk
from core.hyperliquid_research import _max_drawdown, _reason, maybe_run, run_variant, select_variant
from core.state_store import StateStore


def test_failed_gates_are_named():
    assert "30" in _reason(10, 1, 10, 0.1, 0)
    assert "expectancy" in _reason(40, -1, 10, 0.1, 0)
    assert "drawdown" in _reason(40, 1, 35, 0.1, 0)
    assert "holdout" in _reason(40, 1, 10, -0.1, 0) or "walk-forward" in _reason(40, 1, 10, -0.1, 0)
    assert _max_drawdown([100, 120, 70]) > 30


def test_short_history_fails_and_a_failed_night_pauses_the_desk():
    tiny = run_variant(
        {"BTC": [{"t": i, "h": 2, "l": 1, "c": 1.5} for i in range(8)]},
        {"trend_lookback": 10, "revert_lookback": 10, "trend_stop": 0.05, "revert_stop": 0.05},
    )
    assert tiny["passed"] is False
    store = StateStore.local()
    desk = HyperliquidDesk(lambda: store)

    def failed(candles, current):
        return {
            "rows": [{"passed": False, "reason": "fewer than 30 trades", "holdout_return": -0.1}],
            "current": current,
            "chosen": current,
            "switched": False,
            "current_passed": False,
        }

    import core.hyperliquid_research as research

    research.select_variant = failed
    try:
        night = datetime(2026, 12, 2, 2, 5, tzinfo=timezone.utc)
        assert maybe_run(desk, datetime(2026, 12, 2, 9, tzinfo=timezone.utc), {}) is None
        result = maybe_run(desk, night, {})
        assert result["current_passed"] is False
        assert desk.research_paused is True
        assert store.load_blob("hyperliquid_research")["day"] == "2026-12-02"
        assert maybe_run(desk, night, {}) is None
    finally:
        research.select_variant = select_variant


def test_a_better_holdout_switches_and_does_not_pause(monkeypatch):
    current = {"trend_lookback": 20, "revert_lookback": 20, "trend_stop": 0.04, "revert_stop": 0.03}

    def fake(candles, params):
        better = params.get("trend_lookback") == 10 and params.get("trend_stop") == 0.03
        return {
            "params": params,
            "passed": params.get("trend_lookback") != 40,
            "trades": 40,
            "expectancy": 1.0,
            "holdout_return": 0.2 if better else 0.05,
            "losing_window_share": 0.0,
            "max_drawdown_pct": 10,
            "reason": "",
        }

    monkeypatch.setattr("core.hyperliquid_research.run_variant", fake)
    chosen = select_variant({}, current)
    assert chosen["switched"] is True
    assert chosen["chosen"]["trend_lookback"] == 10
