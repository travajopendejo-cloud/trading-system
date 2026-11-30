"""Compare live paper results with the backtest over the same dates.

Costs in the backtest leg are 0.10% fee plus 0.10% slippage per side, the same
charges the paper trend bot uses. Drift is flagged only when there is at least
a week of live results and the live return trails the backtest by more than
5 percentage points. A quiet book is not called a failure.
"""

from __future__ import annotations

from typing import Any

MIN_DAYS = 7
DRIFT_GAP = 5.0
FEE_RATE = 0.001
SLIPPAGE_RATE = 0.001


def judge_drift(
    live_return_pct: float | None,
    backtest_return_pct: float | None,
    days: int,
) -> dict[str, Any]:
    """Return the comparison. Missing or short live history is not a drift flag."""
    costs = "0.10% fee plus 0.10% slippage per side"
    if days < MIN_DAYS or live_return_pct is None or backtest_return_pct is None:
        return {
            "status": "not_enough_live_data",
            "drift": False,
            "days": days,
            "live_return_pct": live_return_pct,
            "backtest_return_pct": backtest_return_pct,
            "gap_pct_points": None,
            "costs": costs,
            "note": "Fewer than 7 days of marked paper results, so drift is not scored.",
        }
    gap = round(float(backtest_return_pct) - float(live_return_pct), 2)
    drift = gap > DRIFT_GAP
    return {
        "status": "drift" if drift else "in_line",
        "drift": drift,
        "days": days,
        "live_return_pct": round(float(live_return_pct), 2),
        "backtest_return_pct": round(float(backtest_return_pct), 2),
        "gap_pct_points": gap,
        "costs": costs,
        "note": (
            "Live paper return is more than 5 percentage points behind the backtest over the same dates."
            if drift
            else "Live paper return is within 5 percentage points of the backtest over the same dates."
        ),
    }
