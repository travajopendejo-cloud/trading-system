"""Caps stay capped, and a restart keeps the day's open and the risk brakes."""

import sys
from datetime import datetime, timezone

import pytest

from core.bounds import cap_tail, remember, rss_mb
from core.config import load_global_config
from core.hyperliquid_desk import HyperliquidDesk
from core.orchestrator import Orchestrator
from core.portfolio_guard import PortfolioGuard
from core.risk import RiskManager
from core.state_store import StateStore
from meme_sniper.core.copy_live import CopyTestRunner


def test_seen_signatures_and_tails_stay_capped():
    seen: set[str] = set()
    order: list[str] = []
    for index in range(5000):
        remember(seen, order, f"sig{index}", 2000)
    assert len(seen) == 2000
    assert len(order) == 2000
    assert "sig0" not in seen
    assert "sig4999" in seen
    assert cap_tail(list(range(900)), 400) == list(range(500, 900))

    runner = CopyTestRunner(http=None, book=None)
    for index in range(5000):
        runner._remember(f"tx{index}")
    assert len(runner.seen) == 2000
    assert len(runner._seen_order) == 2000


def test_daily_open_survives_a_restart_and_repairs_today(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.orchestrator.live_quote",
        lambda symbol: {"price": None, "stale": True, "price_age_seconds": None, "source": None},
    )
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    config = load_global_config("config/global.yaml")
    today = datetime.now(timezone.utc).date().isoformat()
    first = Orchestrator(config)
    first.store = store
    first._pnl_day = today
    first._pnl_open = 10704.0
    first._save_baseline()

    second = Orchestrator(config)
    second.store = store
    assert second._daily_pnl(10797.30) == pytest.approx(93.30, abs=0.02)

    fresh = Orchestrator(config)
    assert fresh._daily_pnl(10025) == pytest.approx(25)

    repaired = StateStore.sqlite(str(tmp_path / "running.db"))
    repaired.save_blob("hyperliquid_desk", {"cash": 900})
    again = Orchestrator(config)
    again.store = repaired
    today = datetime.now(timezone.utc).date().isoformat()
    if today == "2026-12-05":
        assert again._daily_pnl(10797.30) == pytest.approx(93.30, abs=0.02)
    else:
        assert again._daily_pnl(10797.30) == pytest.approx(797.30, abs=0.02)
    store.close()
    repaired.close()


def test_last_mark_and_desk_position_survive_a_restart(tmp_path, monkeypatch):
    import core.live_prices as prices

    prices._BOOK.clear()
    prices._FRESH.clear()
    prices._FETCHED_AT = 0.0
    prices._BOOK["BTC"] = {"price": 51000.0, "at": 1_700_000_000.0, "source": "hyperliquid"}
    saved = prices.export_marks()
    prices._BOOK.clear()
    monkeypatch.setattr(prices, "fetch_all_mids", lambda: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setattr(prices, "fetch_fallback", lambda coin: None)
    prices.restore_marks(saved)
    row = prices.quote("BTC")
    assert row["price"] == 51000.0
    assert row["stale"] is True
    assert row["price"] != 61426.9

    store = StateStore.sqlite(str(tmp_path / "desk.db"))
    store.save_blob(
        "hyperliquid_desk",
        {
            "cash": 980,
            "positions": [
                {
                    "coin": "BTC",
                    "side": "long",
                    "signal": "trend",
                    "entry": 60000,
                    "notional": 200,
                    "stop": 1000,
                    "stop_pct": 0.04,
                    "leverage": 0.2,
                    "opened_at": "2026-12-05T00:00:00+00:00",
                    "funded_at": "2026-12-05T00:00:00+00:00",
                }
            ],
        },
    )
    store.save_blob(
        "hyperliquid_research",
        {
            "current_passed": False,
            "current": {},
            "rows": [{"trades": 11, "reason": "fewer than 30 trades", "params": {}}],
        },
    )
    desk = HyperliquidDesk(lambda: store)
    desk.load()
    assert desk.positions["BTC"]["entry"] == 60000
    assert desk.probation is True
    assert desk.research_paused is False
    again = HyperliquidDesk(lambda: store)
    again.load()
    assert again.positions["BTC"]["entry"] == 60000
    prices._BOOK.clear()
    store.close()


def test_risk_brakes_still_apply_after_a_restart(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "guard.db"))
    guard = PortfolioGuard()
    guard.note_account(10_000, 0)
    guard.note_account(8_800, -1_200)
    assert guard.exposure_scale() == 0.5
    guard.note_account(8_000, -2_000)
    assert guard.state == "cash"
    guard.update_bot("hyperliquid", 1000)
    guard.update_bot("hyperliquid", 840)
    assert "hyperliquid" in guard.paused_bots
    store.save_blob("portfolio_guard", guard.export_state())

    restored = PortfolioGuard()
    restored.load_state(store.load_blob("portfolio_guard"))
    assert restored.state == "cash"
    assert restored.exposure_scale() == 0.0
    assert "hyperliquid" in restored.paused_bots

    risk = RiskManager(10_000, max_drawdown_pct=30, daily_loss_limit_pct=100)
    risk.peak_equity = 10_000
    store.save_blob("risk", risk.export_state())
    restarted = RiskManager(10_000, max_drawdown_pct=30, daily_loss_limit_pct=100)
    restarted.load_state(store.load_blob("risk"))
    restarted.update_equity(6_900)
    assert restarted.halted is True
    assert restarted.peak_equity == 10_000
    store.close()


def test_rss_is_reported_and_paper_import_skips_the_heavy_libraries():
    assert rss_mb() is None or rss_mb() > 0
    code = (
        "import sys\n"
        "import core.orchestrator\n"
        "assert 'pandas' not in sys.modules, sorted(m for m in sys.modules if 'panda' in m)\n"
        "assert 'ccxt' not in sys.modules\n"
    )
    import os
    import subprocess

    env = dict(os.environ)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    done = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
