"""The chop bot stays off because its backtest failed."""

from backtest.chop import score_chop
from backtest.data import ensure_cache
from bots.chop_bot import ChopBot
from core.config import load_global_config


def test_chop_backtest_fails_and_the_bot_stays_off():
    report = score_chop(ensure_cache())
    assert report["passed"] is False
    assert report["oos"]["sharpe"] < 0.8
    assert report["oos"]["max_drawdown_pct"] <= 30
    assert report["holdout"]["total_return_pct"] < 0
    assert "451" in report["funding"]

    config = load_global_config("config/global.yaml")
    entry = next(bot for bot in config.bots if bot["name"] == "chop_bot")
    assert entry["enabled"] is False
    assert config.capital_allocation["chop_bot"] == 0

    class Cfg:
        name = "chop_bot"
        parameters = {}

    bot = ChopBot(Cfg(), allocated_equity=0, trading_mode="live")
    assert bot.trading_mode == "paper"
    assert bot.max_gross == 1.0
