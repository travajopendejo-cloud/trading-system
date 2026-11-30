"""The weekly paper-versus-backtest drift flag."""

from backtest.reality import judge_drift


def test_short_history_is_not_called_drift():
    report = judge_drift(0.0, 12.0, days=3)
    assert report["drift"] is False
    assert report["status"] == "not_enough_live_data"
    assert "0.10%" in report["costs"]


def test_a_real_shortfall_is_flagged_and_a_small_gap_is_not():
    behind = judge_drift(1.0, 10.0, days=30)
    assert behind["drift"] is True
    assert behind["gap_pct_points"] == 9.0
    close = judge_drift(9.0, 10.0, days=30)
    assert close["drift"] is False
    assert close["status"] == "in_line"
