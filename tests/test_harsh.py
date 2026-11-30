"""Harsher costs and walk-forward windows for the 4-coin trend book."""

from backtest.harsh import score_harsh


def test_harsher_trend_book_stays_under_a_30_percent_drop():
    report = score_harsh()
    assert report["costs"].startswith("0.10% fee plus 0.20% slippage")
    assert report["within_30"] is True
    assert report["oos"]["max_drawdown_pct"] <= 30
    assert report["oos"]["cagr_pct"] > 0
    assert report["holdout"]["total_return_pct"] > 0
    assert report["window_count"] == 11
    assert report["losing_windows"] == 2
    assert report["worst_window_drawdown_pct"] <= 30
