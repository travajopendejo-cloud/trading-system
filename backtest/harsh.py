"""Walk-forward the current 4-coin trend book at a harsher slippage.

Fee stays 0.10% per side. Slippage is 0.20% per side instead of 0.10%.
The book is the live one: 25% volatility target, 35% per coin, 1.5x gross cap,
half-size shorts only when Bitcoin is under its 200-day average.
Windows are about 183 days, after a 3-year warmup, through 2025-11-19.
"""

from __future__ import annotations

from dataclasses import replace

from backtest.data import ensure_cache
from backtest.harness import HOLDOUT_END, HOLDOUT_START, _shift_year, _windows
from backtest.moderate import _params, run_window


def harsh_params():
    return replace(_params(0.25, 0.35, 1.5), fee=0.001, slippage=0.002)


def score_harsh(data: dict | None = None) -> dict:
    data = data or ensure_cache()
    params = harsh_params()
    oos_start = _shift_year(data["BTCUSDT"][0]["date"], 3)
    oos = run_window(data, params, oos_start, "2025-11-19", "Harsh trend, 2020-2025", True, 0.5)
    hold = run_window(data, params, HOLDOUT_START, HOLDOUT_END, "Harsh trend, holdout year", True, 0.5)
    windows = []
    for start, end in _windows(oos_start, "2025-11-19"):
        row = run_window(data, params, start, end, f"{start} to {end}", True, 0.5)
        windows.append(
            {
                "start": start,
                "end": end,
                "total_return_pct": row["total_return_pct"],
                "max_drawdown_pct": row["max_drawdown_pct"],
            }
        )
    losing = sum(1 for row in windows if (row["total_return_pct"] or 0) < 0)
    worst = max((row["max_drawdown_pct"] or 0) for row in windows)
    return {
        "costs": "0.10% fee plus 0.20% slippage per side",
        "oos": oos,
        "holdout": hold,
        "window_count": len(windows),
        "losing_windows": losing,
        "worst_window_drawdown_pct": round(worst, 2),
        "within_30": (oos.get("max_drawdown_pct") or 100) <= 30 and worst <= 30,
    }
