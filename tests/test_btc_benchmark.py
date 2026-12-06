"""The monthly Bitcoin buyer is a yardstick. It does not trade the account."""

from datetime import datetime, timezone

import pytest

from core.btc_benchmark import COST, MonthlyBtcBuyer
from core.config import load_global_config
from core.dashboard import DASHBOARD_HTML
from core.orchestrator import Orchestrator
from core.risk import RiskManager
from core.state_store import StateStore


def _quote(price, stale=False):
    return {"price": price, "stale": stale, "price_age_seconds": 1, "source": "hyperliquid"}


def test_first_buy_monthly_idempotency_and_stale_marks():
    store = StateStore.local()
    buyer = MonthlyBtcBuyer(12_000, lambda: store)
    now = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)
    assert buyer.maybe_buy(40_000, True, now, 10_500) is None
    assert buyer.buys == []
    first = buyer.maybe_buy(40_000, False, now, 10_500)
    assert first["month"] == "2026-12"
    assert first["spent"] == 1000
    assert first["btc"] == pytest.approx(1000 / (40_000 * (1 + COST)))
    assert buyer.maybe_buy(41_000, False, now, 10_500) is None
    assert len(buyer.buys) == 1
    nxt = datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc)
    second = buyer.maybe_buy(42_000, False, nxt, 10_800)
    assert second["month"] == "2027-01"
    assert len(buyer.buys) == 2
    page = buyer.status(42_000, 10_800)
    assert page["invested"] == 2000
    assert page["buys_done"] == 2
    assert page["average_price"] == pytest.approx(2000 / page["btc"])
    assert page["book_return_pct"] == pytest.approx((10_800 / 10_500 - 1) * 100, abs=0.01)
    assert page["book_equity_at_start"] == 10_500


def test_restart_does_not_buy_the_same_month_twice(tmp_path):
    path = tmp_path / "paper.db"
    store = StateStore.sqlite(str(path))
    now = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)
    first = MonthlyBtcBuyer(10_000, lambda: store)
    assert first.maybe_buy(50_000, False, now, 10_200) is not None
    store.close()
    again_store = StateStore.sqlite(str(path))
    second = MonthlyBtcBuyer(10_000, lambda: again_store)
    assert second.maybe_buy(51_000, False, now, 10_200) is None
    assert len(second.buys) == 1
    assert second.buys[0]["price"] == 50_000
    again_store.close()


def test_benchmark_is_not_part_of_account_equity_or_the_risk_brake(monkeypatch):
    monkeypatch.setattr("core.orchestrator.live_quote", lambda symbol: _quote(40_000))
    monkeypatch.setattr("core.orchestrator.cached_quote", lambda symbol: _quote(40_000))
    config = load_global_config("config/global.yaml")
    orchestrator = Orchestrator(config)
    orchestrator.risk = RiskManager(initial_equity=10_000)
    status = orchestrator.get_status()
    bench = status["benchmark"]
    assert bench["buys_done"] == 1
    assert bench["invested"] == pytest.approx(10_000 / 12, abs=0.02)
    assert bench["btc"] > 0
    assert status["equity"] == pytest.approx(10_000)
    assert status["initial_equity"] == 10_000
    assert orchestrator.guard.paused_bots == set()
    assert orchestrator.guard.peak == pytest.approx(10_000)
    assert orchestrator.risk.halted is False
    assert "benchmark-body" in DASHBOARD_HTML
    again = orchestrator.get_status()
    assert again["benchmark"]["buys_done"] == 1
    assert again["equity"] == pytest.approx(status["equity"])
