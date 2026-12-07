"""Shorts are half size in dollars, and the account is marked to market."""

from types import SimpleNamespace

import pytest

from bots.ensemble_trend_bot import EnsembleTrendBot
from core.config import load_global_config
from core.orchestrator import Orchestrator
from core.positions import blend_entry, coin_position, entry_from_orders, unrealized_pnl, within_caps
from core.risk import RiskManager
from core.state_store import StateStore
from meme_sniper.core.service import MemeSniperService
from meme_sniper.core.settings import load_sniper_config


EQUITY = 9600.0
PER_COIN = 0.35
SHORT_SCALE = 0.5
LIVE_WEIGHTS = {
    "BTCUSDT": -0.175,
    "ETHUSDT": -0.1631,
    "SOLUSDT": -0.1138,
    "HYPEUSDT": -0.0424,
}
LIVE_PRICES = {
    "BTCUSDT": 61550.0,
    "ETHUSDT": 1742.39,
    "SOLUSDT": 72.26,
    "HYPEUSDT": 66.06,
}


class Config:
    name = "ensemble_trend"
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT"]
    parameters = {"shorts": True, "short_scale": 0.5}


def test_live_shorts_are_half_size_dollars_not_coin_weights():
    half_cap = PER_COIN * SHORT_SCALE * EQUITY
    long_cap = PER_COIN * EQUITY
    assert half_cap == 1680
    for symbol, weight in LIVE_WEIGHTS.items():
        price = LIVE_PRICES[symbol]
        sized = coin_position(weight, EQUITY, price)
        assert sized["notional"] == abs(weight) * EQUITY
        assert sized["notional"] <= half_cap + 1e-6
        assert within_caps(sized["notional"], EQUITY, PER_COIN, short=True, short_scale=SHORT_SCALE)
        assert abs(sized["amount"]) * price == pytest.approx(sized["notional"])
    # Bitcoin's weight times its price looked like $10,771. The cheap coins looked like a few dollars.
    assert coin_position(-0.175, EQUITY, 61550)["notional"] < 0.175 * 61550
    assert coin_position(-0.1631, EQUITY, 1742.39)["notional"] > 0.1631 * 1742.39
    btc = coin_position(LIVE_WEIGHTS["BTCUSDT"], EQUITY, LIVE_PRICES["BTCUSDT"])
    assert btc["notional"] == half_cap
    assert btc["notional"] == 0.5 * long_cap
    assert round(abs(btc["amount"]), 8) == round(1680 / 61550, 8)
    assert not within_caps(0.35 * EQUITY, EQUITY, PER_COIN, short=True, short_scale=SHORT_SCALE)
    assert within_caps(0.35 * EQUITY, EQUITY, PER_COIN, short=False, short_scale=SHORT_SCALE)


def _quote(symbol, price):
    return {"price": price, "stale": False, "price_age_seconds": 1, "source": "test"}


def test_status_reports_coin_amounts_and_marks_a_short_loss(monkeypatch):
    def prices(symbol):
        key = symbol if str(symbol).endswith("USDT") else f"{symbol}USDT"
        if key == "BTCUSDT":
            return _quote(symbol, 70000.0)
        return _quote(symbol, LIVE_PRICES.get(key))

    monkeypatch.setattr("core.orchestrator.live_quote", prices)
    bot = SimpleNamespace(
        running=False,
        config=Config(),
        status_note="",
        equity=EQUITY,
        allocated_equity=EQUITY,
        weights=dict(LIVE_WEIGHTS),
        last_prices=dict(LIVE_PRICES),
        entry_prices=dict(LIVE_PRICES),
        paper_orders=[],
    )
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    orchestrator.risk = RiskManager(initial_equity=10_000)
    orchestrator.bots["ensemble_trend"] = bot
    status = orchestrator.get_status()
    by_symbol = {row["symbol"]: row for row in status["positions"]}
    assert set(by_symbol) == set(LIVE_WEIGHTS)
    for symbol, weight in LIVE_WEIGHTS.items():
        row = by_symbol[symbol]
        assert row["side"] == "short"
        assert row["notional"] == round(abs(weight) * EQUITY, 2)
        assert within_caps(row["notional"], EQUITY, PER_COIN, short=True, short_scale=SHORT_SCALE)
        assert row["amount"] * row["entry_price"] == pytest.approx(row["notional"], abs=0.01)
    btc = by_symbol["BTCUSDT"]
    assert btc["notional"] == 1680
    assert btc["mark_price"] == 70000
    loss = unrealized_pnl(-1680 / LIVE_PRICES["BTCUSDT"], LIVE_PRICES["BTCUSDT"], 70000)
    assert loss < 0
    # The shared book rounds each bot to cents, the same figure the performance page uses.
    assert status["equity"] == pytest.approx(10_000 + loss, abs=0.01)
    assert status["daily_pnl"] == status["equity"] - 10_000
    assert status["drawdown_pct"] > 0
    assert orchestrator.risk.equity == status["equity"]
    assert orchestrator.guard.equity == status["equity"]
    assert orchestrator.guard.exposure_scale() == 1.0


def test_saved_weight_is_rewritten_as_coin_amount_without_a_new_order(tmp_path):
    store = StateStore.sqlite(str(tmp_path / "paper.db"))
    bot = EnsembleTrendBot(Config(), allocated_equity=EQUITY, trading_mode="paper")
    bot.attach_store(store)
    bot.weights = {"BTCUSDT": -0.175}
    bot.last_prices = {"BTCUSDT": 61550.0}
    bot.entry_prices = {"BTCUSDT": 61550.0}
    bot.paper_orders = []
    bot._persist()
    row = store.load_positions("ensemble_trend")[0]
    assert row["side"] == "short"
    assert row["amount"] == pytest.approx(1680 / 61550)
    assert row["amount"] * row["entry_price"] == pytest.approx(1680)
    assert bot.paper_orders == []
    store.close()


def test_average_entry_comes_from_the_paper_fill():
    assert blend_entry(None, 0.0, -0.175, 61550.0) == 61550.0
    averaged = blend_entry(100.0, -0.10, -0.20, 80.0)
    assert averaged == 90.0
    assert entry_from_orders(
        [{"symbol": "BTCUSDT", "side": "sell", "usd": 1680, "price": 61550.0}],
        "BTCUSDT",
    ) == 61550.0


def test_empty_sniper_uses_the_two_percent_allocation():
    service = MemeSniperService(load_sniper_config())
    service.config["capital"]["initial"] = 200
    service.sniper.risk.capital = 1000
    service.sniper.risk.initial_capital = 1000
    service.sniper.risk.daily_pnl = 0
    service.use_allocated_capital()
    assert service.sniper.risk.capital == 200
    assert service.sniper.risk.initial_capital == 200

    service.sniper.risk.capital = 1000
    service.sniper.risk.positions["mint"] = object()
    service.use_allocated_capital()
    assert service.sniper.risk.capital == 1000
