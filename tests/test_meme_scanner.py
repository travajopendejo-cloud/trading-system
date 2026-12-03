"""Paper scanner: public lists, hard safety filters, and logged fills. No network."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from core.state_store import StateStore
from meme_sniper.core.filters import TokenInfo
from meme_sniper.core.http_client import TemporaryFetchError
from meme_sniper.core.scanner import (
    ScanResult,
    parse_rugcheck_summary,
    parse_solana_mints,
    scanner_reject_reason,
)
from meme_sniper.core.service import MemeSniperService
from meme_sniper.core.settings import load_sniper_config
from meme_sniper.core.sniper import MemeSniper

MINT = "Hyqxt1vPTpCmgWpSeYygyuRL25b5CBVuqWGAHpyYpump"
OTHER = "So11111111111111111111111111111111111111112"


def rules() -> dict[str, float]:
    return {
        "min_lp_locked_pct": 80,
        "max_top10_holders_pct": 30,
        "min_liquidity_usd": 100_000,
        "min_age_seconds": 24 * 3600,
        "max_volume_to_liquidity": 20,
    }


def candidate(**overrides) -> TokenInfo:
    token = TokenInfo(
        symbol="SAFE",
        address=MINT,
        price=1.0,
        liquidity_usd=150_000,
        age_seconds=48 * 3600,
        mint_revoked=True,
        freeze_revoked=True,
        holder_checked=True,
        top10_holders_pct=18,
        safety_checked=True,
    )
    token.extra.update(
        {
            "lp_locked_pct": 95,
            "volume_h24": 400_000,
            "volume_h1": 40_000,
            "change_h1": 4,
            "change_h24": 12,
            "rug_dangers": [],
        }
    )
    for key, value in overrides.items():
        if key in token.extra or key in {"lp_locked_pct", "volume_h24", "volume_h1", "change_h1", "change_h24", "rug_dangers"}:
            token.extra[key] = value
        else:
            setattr(token, key, value)
    return token


def test_filters_reject_each_failed_check_and_pass_a_safe_mover():
    assert scanner_reject_reason(candidate(), rules()) is None
    cases = [
        (candidate(mint_revoked=False), "Mint"),
        (candidate(freeze_revoked=False), "Freeze"),
        (candidate(lp_locked_pct=40), "LP"),
        (candidate(lp_locked_pct=None), "LP"),
        (candidate(top10_holders_pct=45), "Top 10"),
        (candidate(holder_checked=False), "Top 10"),
        (candidate(liquidity_usd=50_000), "Liquidity"),
        (candidate(age_seconds=3600), "24 hours"),
        (candidate(volume_h24=150_000 * 21), "volume"),
        (candidate(rug_dangers=["Mint can create tokens"]), "RugCheck"),
        (candidate(change_h1=-1), "1h and 24h"),
        (candidate(volume_h1=100), "Volume is not rising"),
    ]
    for token, needle in cases:
        reason = scanner_reject_reason(token, rules())
        assert reason is not None
        assert needle in reason


def test_public_lists_yield_solana_mints_and_rugcheck_fields():
    boosts = [{"chainId": "solana", "tokenAddress": MINT}, {"chainId": "ethereum", "tokenAddress": "0xabc"}]
    assert parse_solana_mints(boosts) == [MINT]
    gecko = {
        "data": [
            {"relationships": {"base_token": {"data": {"id": f"solana_{MINT}"}}}},
            {"relationships": {"base_token": {"data": {"id": "eth_0xabc"}}}},
        ]
    }
    assert parse_solana_mints(gecko) == [MINT]
    trending = {"coins": [{"item": {"platforms": {"solana": OTHER}}}]}
    assert parse_solana_mints(trending) == [OTHER]
    summary = parse_rugcheck_summary(
        {
            "mintAuthority": None,
            "freezeAuthority": None,
            "lpLockedPct": 92,
            "risks": [{"name": "Low holders", "level": "warn"}],
            "topHolders": [
                {"address": "pool", "pct": 40, "label": "Raydium LP"},
                {"address": "1nc1nerator11111111111111111111111111111111", "pct": 10},
                {"address": "holder", "pct": 12},
                {"address": "other", "pct": 4},
            ],
        }
    )
    assert summary["mint_revoked"] is True
    assert summary["freeze_revoked"] is True
    assert summary["lp_locked_pct"] == 92
    assert summary["top10_holders_pct"] == 16
    assert summary["dangers"] == []
    danger = parse_rugcheck_summary({"mintAuthority": None, "freezeAuthority": None, "risks": [{"name": "Honeypot", "level": "danger"}]})
    assert danger["dangers"] == ["Honeypot"]


class MapHttp:
    def __init__(self, routes):
        self.routes = routes

    async def get_json(self, url):
        for key, value in self.routes.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value
        raise TemporaryFetchError("missing")


def test_scanner_skips_a_rate_limit_and_rejects_a_danger_token():
    from meme_sniper.core.scanner import MemeScanner

    pair = {
        "chainId": "solana",
        "dexId": "raydium",
        "pairAddress": "pair",
        "baseToken": {"address": MINT, "symbol": "SAFE"},
        "quoteToken": {"address": OTHER, "symbol": "SOL"},
        "priceUsd": "1.5",
        "liquidity": {"usd": 200000},
        "volume": {"h1": 20000, "h24": 100000},
        "priceChange": {"h1": 3, "h24": 10},
        "pairCreatedAt": 1_700_000_000_000,
    }
    http = MapHttp(
        {
            "rugcheck": {
                "mintAuthority": "still-on",
                "freezeAuthority": None,
                "lpLockedPct": 99,
                "risks": [],
                "topHolders": [{"address": "holder", "pct": 5}],
            },
            "token-boosts/top": TemporaryFetchError("HTTP 429"),
            "token-boosts/latest": [{"chainId": "solana", "tokenAddress": MINT}],
            "token-profiles": [],
            "search": {"pairs": []},
            "geckoterminal": {"data": []},
            "coingecko": {"coins": []},
            f"tokens/{MINT}": {"pairs": [pair]},
        }
    )
    scanner = MemeScanner(http, {"scanner": {"enabled": True, "max_lookups": 2, "min_age_hours": 0}})
    result = asyncio.run(scanner.poll())
    assert isinstance(result, ScanResult)
    assert result.candidates == []
    assert result.rejections
    assert "Mint" in result.rejections[0]["reason"]


def test_missing_authority_and_timeouts_are_not_fake_rejections():
    from meme_sniper.core.scanner import INCOMPLETE, MemeScanner

    assert scanner_reject_reason(candidate(mint_revoked=None), rules()) == INCOMPLETE

    class Flaky:
        def __init__(self):
            self.calls = []

        async def get_json(self, url):
            self.calls.append(url)
            if "tokens/" in url and url.count("tokens/") == 1 and "report" not in url and self.calls.count(url) == 1:
                raise TemporaryFetchError("HTTP 429")
            if "search?q=" in url:
                return {"pairs": [{
                    "chainId": "solana",
                    "dexId": "raydium",
                    "baseToken": {"address": MINT, "symbol": "SAFE"},
                    "quoteToken": {"address": OTHER, "symbol": "SOL"},
                    "priceUsd": "2",
                    "liquidity": {"usd": 200000},
                    "volume": {"h1": 20000, "h24": 100000},
                    "priceChange": {"h1": 3, "h24": 10},
                    "pairCreatedAt": 1_700_000_000_000,
                }]}
            if "/report/summary" in url:
                return {"lpLockedPct": 99, "risks": []}
            if "/report" in url:
                raise TemporaryFetchError("timeout")
            if "token-boosts/top" in url:
                return [{"chainId": "solana", "tokenAddress": MINT}]
            return []

    scanner = MemeScanner(Flaky(), {"scanner": {"enabled": True, "max_lookups": 1, "fetch_attempts": 2, "min_age_hours": 0}})
    result = asyncio.run(scanner.poll())
    assert result.candidates == []
    assert result.rejections == []
    assert all("Market data unavailable" not in row["reason"] for row in result.rejections)


def test_scanner_sizes_caps_and_refuses_a_quick_reentry():
    sniper = MemeSniper(load_sniper_config())
    sniper.risk.capital = 200
    sniper.executor.cost_rate = 0
    first = candidate()
    opened = sniper.open_scanner_trade(first)
    assert opened is not None
    assert opened.source == "scanner"
    assert abs(opened.amount * opened.entry_price - 25) < 1e-6
    assert abs(opened.entry_price - 1.02) < 1e-9
    assert sniper.open_scanner_trade(first) is None
    assert any("24h" in row["reason"] for row in sniper.rejections)
    now = datetime.now(timezone.utc)
    for index in range(4):
        token = candidate()
        token.address = f"{MINT[:-1]}{index}"
        token.symbol = f"S{index}"
        sniper.scanner_recent.pop(token.address, None)
        assert sniper.open_scanner_trade(token, now=now) is not None
    assert len(sniper.risk.positions) == 5
    extra = candidate()
    extra.address = MINT[:-1] + "Z"
    extra.symbol = "FULL"
    assert sniper.open_scanner_trade(extra, now=now) is None
    assert any("Max open" in row["reason"] for row in sniper.rejections)


def test_scanner_exits_and_logs_the_paper_fills():
    config = load_sniper_config()
    assert config["sources"]["wallet_copy"] is False
    assert config["leverage"] == 1
    service = MemeSniperService(config, http=MapHttp({}))
    service.store = StateStore.local()
    sniper = service.sniper
    sniper.risk.capital = 200
    token = candidate()
    sniper.executor.cost_rate = 0
    sniper.scanner_cost_rate = 0
    position = sniper.open_scanner_trade(token)
    service._record_sniper_fills()
    assert service.store.trade_events()[0]["action"] == "open"
    assert service.store.trade_events()[0]["reason"] == "rebalance"
    assert sniper.check_position(position.key, 2.0) == "2x"
    assert abs(sniper.risk.positions[position.key].amount - 12.5) < 1e-6
    service._record_sniper_fills()
    assert any(row["action"] == "reduce" and row["reason"] == "2x" for row in service.store.trade_events())
    assert sniper.check_position(position.key, 3.0) == "3x"
    assert position.key not in sniper.risk.positions
    service._record_sniper_fills()
    closed = [row for row in service.store.trade_events() if row["reason"] == "3x"]
    assert closed and closed[0]["action"] == "close"

    sniper.scanner_recent.clear()
    stopped = sniper.open_scanner_trade(candidate())
    assert stopped is not None
    assert sniper.check_position(stopped.key, stopped.entry_price * 0.70) == "stop"
    service._record_sniper_fills()
    assert any(row["action"] == "close" and row["reason"] == "stop-out" for row in service.store.trade_events())

    sniper.scanner_recent.clear()
    aged = sniper.open_scanner_trade(candidate())
    assert aged is not None
    aged.entry_time = datetime.now(timezone.utc) - timedelta(hours=73)
    assert sniper.check_position(aged.key, aged.entry_price) == "time"
    summary = service.status_summary()
    assert summary["copying"] == []
    assert summary["mode"] == "paper"
    assert summary["scanner"]["enabled"] is True
    assert summary["capital"] > 0
