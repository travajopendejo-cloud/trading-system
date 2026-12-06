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
    first = buyer.maybe_buy(50_000, False, now, 10_500)
    assert first["month"] == "2026-12"
    assert first["spent"] == 2000
    assert first["opening"] is True
    assert first["btc"] == pytest.approx(2000 / (50_000 * (1 + COST)))
    assert buyer.dip is None
    assert buyer.maybe_buy(41_000, False, now, 10_500) is None
    assert len(buyer.buys) == 1
    nxt = datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc)
    second = buyer.maybe_buy(42_000, False, nxt, 10_800)
    assert second["month"] == "2027-01"
    assert second["spent"] == pytest.approx((12_000 - 2000) / 11, abs=0.01)
    assert len(buyer.buys) == 2
    page = buyer.status(42_000, 10_800)
    assert page["invested"] == pytest.approx(2000 + second["spent"], abs=0.01)
    assert page["buys_done"] == 2
    assert page["average_price"] == pytest.approx(page["invested"] / page["btc"])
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
    monkeypatch.setattr("core.orchestrator.live_quote", lambda symbol: _quote(50_000))
    monkeypatch.setattr("core.orchestrator.cached_quote", lambda symbol: _quote(50_000))
    config = load_global_config("config/global.yaml")
    orchestrator = Orchestrator(config)
    orchestrator.risk = RiskManager(initial_equity=10_000)
    status = orchestrator.get_status()
    bench = status["benchmark"]
    assert bench["buys_done"] == 1
    assert bench["invested"] == pytest.approx(2000, abs=0.02)
    assert bench["opening_buy"] == 2000
    assert bench["dip_done"] is False
    assert "Dip buy at $40k" in DASHBOARD_HTML
    assert "larger $" in DASHBOARD_HTML or "opening_buy" in DASHBOARD_HTML
    assert bench["btc"] > 0
    assert status["equity"] == pytest.approx(10_000)
    assert status["initial_equity"] == 10_000
    assert orchestrator.guard.paused_bots == set()
    assert orchestrator.guard.peak == pytest.approx(10_000)
    assert orchestrator.risk.halted is False
    assert "benchmark-body" in DASHBOARD_HTML
    assert "larger $" in DASHBOARD_HTML


def test_a_budget_under_two_thousand_is_spent_on_the_first_buy():
    store = StateStore.local()
    buyer = MonthlyBtcBuyer(1_500, lambda: store)
    now = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)
    first = buyer.maybe_buy(50_000, False, now, 1_500)
    assert first["spent"] == 1500
    assert buyer.status()["opening_capped"] is True
    later = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert buyer.maybe_buy(40_000, False, later, 1_500) is None


def test_an_old_equal_slice_opening_buy_is_resized_without_a_new_price():
    store = StateStore.local()
    store.save_blob(
        "btc_benchmark",
        {
            "buys": [{"month": "2026-12", "date": "2026-12-06", "price": 44000, "fill_price": 44132, "btc": 0.018, "spent": round(10_000 / 12, 2)}],
            "started_at": "2026-12-06T14:00:00Z",
            "book_equity_at_start": 10800,
            "budget": 10_000,
        },
    )
    buyer = MonthlyBtcBuyer(10_000, lambda: store)
    now = datetime(2026, 12, 6, 16, tzinfo=timezone.utc)
    assert buyer.maybe_buy(99_000, False, now, 10800) is None
    assert len(buyer.buys) == 1
    assert buyer.buys[0]["spent"] == 2000
    assert buyer.buys[0]["price"] == 44000


def test_dip_buy_happens_once_at_or_below_40k_and_shrinks_later_buys(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    buyer = MonthlyBtcBuyer(10_000, lambda: store)
    now = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)
    assert buyer.maybe_buy(39_000, True, now, 10_000) is None
    assert buyer.dip is None
    opening = buyer.maybe_buy(50_000, False, now, 10_000)
    assert opening["spent"] == 2000
    assert buyer.dip is None
    assert buyer.monthly_spend() == pytest.approx(8_000 / 11, abs=0.01)
    later = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    dip = buyer.maybe_buy(40_000, False, later, 10_000)
    assert dip["spent"] == 2000
    assert dip["price"] == 40_000
    assert buyer.maybe_buy(30_000, False, later, 10_000) is None
    assert buyer.dip["spent"] == 2000
    assert buyer.monthly_spend() == pytest.approx(6_000 / 11, abs=0.01)
    page = buyer.status(40_000, 10_000)
    assert page["dip_text"] == "Dip buy at $40k: done at $40,000.00."
    assert page["invested"] == pytest.approx(4000, abs=0.02)
    store.close()
    restored = MonthlyBtcBuyer(10_000, lambda: StateStore.sqlite(str(tmp_path / "paper.db")))
    assert restored.maybe_buy(35_000, False, later, 10_000) is None
    assert restored.dip["price"] == 40_000
    small_store = StateStore.local()
    small = MonthlyBtcBuyer(3_000, lambda: small_store)
    assert small.maybe_buy(50_000, False, now, 3_000)["spent"] == 2000
    thin = small.maybe_buy(39_000, False, later, 3_000)
    assert thin["spent"] == 1000
    assert small.monthly_spend() == 0
