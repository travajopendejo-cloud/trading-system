"""The wider trend book keeps the leverage ceilings."""

from core.config import load_bot_config


def test_wider_trend_has_many_coins_and_the_same_caps():
    config = load_bot_config("config/ensemble_trend.yaml")
    assert 10 <= len(config.symbols) <= 15
    assert config.parameters["per_coin_cap"] == 0.35
    assert config.parameters["gross_cap"] == 1.5
    assert config.parameters["max_model_weight"] == 1.5
    assert config.parameters["target_vol"] == 0.06
    assert config.parameters["shorts"] is False
    assert "HYPE/USDT" not in config.symbols
