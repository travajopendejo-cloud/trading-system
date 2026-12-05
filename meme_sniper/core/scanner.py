"""Safety-filtered paper scanner. It never sends a live order and never uses leverage.

Public lists are read every few minutes. A coin is a candidate only when every
safety check passes and the short-term tape is up. Rate limits and timeouts
skip that source and leave the rest of the poll running.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from meme_sniper.core.constants import (
    BURN_OWNERS,
    COINGECKO_TRENDING_URL,
    DEXSCREENER_BOOSTS_TOP_URL,
    DEXSCREENER_BOOSTS_URL,
    DEXSCREENER_PROFILES_URL,
    DEXSCREENER_SEARCH_URL,
    DEXSCREENER_TOKEN_URL,
    GECKOTERMINAL_TRENDING_URL,
    RUGCHECK_REPORT_URL,
    RUGCHECK_SUMMARY_URL,
)
from meme_sniper.core.filters import TokenInfo
from meme_sniper.core.http_client import HttpJson, PermanentFetchError, TemporaryFetchError
from meme_sniper.core.parsers import looks_like_mint, token_info_from_dexscreener

logger = logging.getLogger(__name__)

INCOMPLETE = "safety report incomplete"


@dataclass
class ScanResult:
    candidates: list[TokenInfo] = field(default_factory=list)
    rejections: list[dict[str, str]] = field(default_factory=list)


def _float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_solana_mints(payload: Any) -> list[str]:
    """Pull Solana mints out of DexScreener lists, search pairs, Gecko pools, or CoinGecko."""
    found: list[str] = []
    rows: list[Any]
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("pairs"), list):
            rows = payload["pairs"]
        elif isinstance(payload.get("data"), list):
            rows = payload["data"]
        elif isinstance(payload.get("coins"), list):
            rows = payload["coins"]
        else:
            rows = [payload]
    else:
        return []
    for row in rows:
        if not isinstance(row, dict):
            continue
        found.extend(_mints_from_row(row))
    unique: list[str] = []
    seen: set[str] = set()
    for mint in found:
        if mint in seen:
            continue
        seen.add(mint)
        unique.append(mint)
    return unique


def _mints_from_row(row: dict[str, Any]) -> list[str]:
    chain = str(row.get("chainId") or row.get("chain") or "").lower()
    if chain and chain not in {"solana", "sol"}:
        return []
    direct = row.get("tokenAddress") or row.get("mint")
    if looks_like_mint(direct) and _row_is_solana(row):
        return [direct]
    base = row.get("baseToken") if isinstance(row.get("baseToken"), dict) else {}
    if looks_like_mint(base.get("address")) and _row_is_solana(row):
        return [base["address"]]
    relationships = row.get("relationships") if isinstance(row.get("relationships"), dict) else {}
    base_token = (relationships.get("base_token") or {}).get("data") or {}
    token_id = str(base_token.get("id") or "")
    if token_id.lower().startswith("solana_"):
        mint = token_id.split("_", 1)[1]
        if looks_like_mint(mint):
            return [mint]
    item = row.get("item") if isinstance(row.get("item"), dict) else row
    platforms = item.get("platforms") if isinstance(item.get("platforms"), dict) else {}
    solana = platforms.get("solana")
    if looks_like_mint(solana):
        return [solana]
    return []


def _row_is_solana(row: dict[str, Any]) -> bool:
    chain = str(row.get("chainId") or row.get("chain") or "solana").lower()
    return chain in {"solana", "sol", ""}


def parse_rugcheck_summary(payload: Any) -> dict[str, Any]:
    """Read the public RugCheck summary. Missing fields stay unknown and fail closed."""
    if not isinstance(payload, dict):
        return {
            "mint_revoked": None,
            "freeze_revoked": None,
            "lp_locked_pct": None,
            "top10_holders_pct": None,
            "dangers": ["RugCheck summary was unreadable"],
        }
    dangers = []
    for risk in payload.get("risks") or []:
        if not isinstance(risk, dict):
            continue
        level = str(risk.get("level") or "").lower()
        if level == "danger":
            name = str(risk.get("name") or risk.get("description") or "RugCheck danger")
            dangers.append(name)
    return {
        "mint_revoked": _authority_revoked(payload, "mint", dangers),
        "freeze_revoked": _authority_revoked(payload, "freeze", dangers),
        "lp_locked_pct": _lp_locked_pct(payload),
        "top10_holders_pct": _top10_excluding_lp(payload.get("topHolders")),
        "dangers": dangers,
    }


def _authority_revoked(payload: dict[str, Any], kind: str, dangers: list[str]) -> bool | None:
    key = "mintAuthority" if kind == "mint" else "freezeAuthority"
    if any(kind in item.lower() and "authority" in item.lower() for item in dangers):
        return False
    if key not in payload and f"{kind}_authority" not in payload:
        nested = payload.get("token") if isinstance(payload.get("token"), dict) else {}
        if key not in nested and f"{kind}Authority" not in nested:
            return None
        payload = nested
        key = key if key in payload else f"{kind}Authority"
    value = payload.get(key)
    return value in (None, "", "revoked", False)


def _lp_locked_pct(payload: dict[str, Any]) -> float | None:
    direct = _float(payload.get("lpLockedPct"))
    if direct is None:
        direct = _float(payload.get("lp_locked_pct"))
    if direct is not None:
        return direct * 100.0 if direct <= 1 else direct
    best = None
    for market in payload.get("markets") or []:
        if not isinstance(market, dict):
            continue
        lp = market.get("lp") if isinstance(market.get("lp"), dict) else market
        value = _float(lp.get("lpLockedPct") if isinstance(lp, dict) else None)
        if value is None:
            continue
        if value <= 1:
            value *= 100.0
        best = value if best is None else max(best, value)
    return best


def _top10_excluding_lp(holders: Any) -> float | None:
    if not isinstance(holders, list) or not holders:
        return None
    kept: list[float] = []
    for holder in holders:
        if not isinstance(holder, dict) or _is_lp_or_burn(holder):
            continue
        pct = _float(holder.get("pct") if holder.get("pct") is not None else holder.get("percentage"))
        if pct is None:
            continue
        kept.append(pct)
    if not kept:
        return None
    if max(kept) <= 1:
        kept = [pct * 100.0 for pct in kept]
    kept.sort(reverse=True)
    return sum(kept[:10])


def _is_lp_or_burn(holder: dict[str, Any]) -> bool:
    if holder.get("isLp") or holder.get("lp") or holder.get("burned"):
        return True
    address = holder.get("address") or holder.get("owner")
    if address in BURN_OWNERS:
        return True
    label = " ".join(
        str(holder.get(key) or "")
        for key in ("owner", "label", "tag", "type", "name")
    ).lower()
    return any(word in label for word in (" lp", "lp ", "burn", "pool", "raydium", "pumpswap", "amm"))


def scanner_reject_reason(token: TokenInfo, rules: dict[str, float]) -> str | None:
    """None when every hard check and the momentum check pass.

    A missing authority is not the same as an authority that is still on.
    The short RugCheck summary does not include those fields.
    """
    if token.mint_revoked is None or token.freeze_revoked is None:
        return INCOMPLETE
    if token.mint_revoked is not True:
        return "Mint authority is still on, so more tokens can be created"
    if token.freeze_revoked is not True:
        return "Freeze authority is on, so sells can be frozen"
    lp_locked = _float(token.extra.get("lp_locked_pct"))
    if lp_locked is None or lp_locked < rules["min_lp_locked_pct"]:
        return "LP is not mostly locked or burned" if lp_locked is not None else "LP lock could not be checked"
    if token.top10_holders_pct is None or not token.holder_checked:
        return "Top 10 holders could not be checked"
    if token.top10_holders_pct > rules["max_top10_holders_pct"]:
        return f"Top 10 holders too concentrated ({token.top10_holders_pct:.1f}%)"
    if token.liquidity_usd < rules["min_liquidity_usd"]:
        return f"Liquidity too low (${token.liquidity_usd:.0f})"
    if token.age_seconds < rules["min_age_seconds"]:
        return "Younger than 24 hours"
    volume = _float(token.extra.get("volume_h24"))
    if volume is None or token.liquidity_usd <= 0:
        return "24h volume could not be checked"
    if volume / token.liquidity_usd > rules["max_volume_to_liquidity"]:
        return "24h volume is too large versus liquidity"
    dangers = token.extra.get("rug_dangers") or []
    if dangers:
        return f"RugCheck danger: {dangers[0]}"
    return momentum_reject_reason(token)


def momentum_reject_reason(token: TokenInfo) -> str | None:
    change_1h = _float(token.extra.get("change_h1"))
    change_24h = _float(token.extra.get("change_h24"))
    volume_1h = _float(token.extra.get("volume_h1"))
    volume_24h = _float(token.extra.get("volume_h24"))
    if change_1h is None or change_24h is None or volume_1h is None or volume_24h is None:
        return "Momentum could not be checked"
    if change_1h <= 0 or change_24h <= 0:
        return "Price is not up over both 1h and 24h"
    if volume_1h <= 0 or volume_1h * 24 <= volume_24h:
        return "Volume is not rising"
    return None


def apply_rugcheck(token: TokenInfo, summary: dict[str, Any]) -> None:
    parsed = parse_rugcheck_summary(summary)
    token.mint_revoked = parsed["mint_revoked"]
    token.freeze_revoked = parsed["freeze_revoked"]
    token.extra["lp_locked_pct"] = parsed["lp_locked_pct"]
    token.extra["rug_dangers"] = list(parsed["dangers"])
    if parsed["top10_holders_pct"] is not None:
        token.top10_holders_pct = float(parsed["top10_holders_pct"])
        token.holder_checked = True
    token.safety_checked = True
    token.safety_note = ""


class MemeScanner:
    def __init__(self, http: HttpJson, config: dict[str, Any] | None = None) -> None:
        section = (config or {}).get("scanner") or {}
        self.http = http
        self.enabled = bool(section.get("enabled", True))
        self.interval_seconds = max(60.0, float(section.get("interval_seconds", 600)))
        self.max_lookups = max(1, int(section.get("max_lookups", 4)))
        self.fetch_attempts = max(1, int(section.get("fetch_attempts", 3)))
        self.include_eth_base = bool(section.get("include_eth_base", False))
        self.rules = {
            "min_lp_locked_pct": float(section.get("min_lp_locked_pct", 80)),
            "max_top10_holders_pct": float(section.get("max_top10_holders_pct", 30)),
            "min_liquidity_usd": float(section.get("min_liquidity_usd", 100_000)),
            "min_age_seconds": float(section.get("min_age_hours", 24)) * 3600.0,
            "max_volume_to_liquidity": float(section.get("max_volume_to_liquidity", 20)),
        }
        self._last_mints: list[str] = []
        self._reports: dict[str, tuple[float, dict]] = {}

    async def poll(self) -> ScanResult:
        result = ScanResult()
        if not self.enabled:
            return result
        mints = await self._candidate_mints()
        self._last_mints = mints
        for mint in mints[: self.max_lookups]:
            try:
                token = await self._review(mint)
            except (TemporaryFetchError, PermanentFetchError) as exc:
                logger.info("Scanner skipped %s after retries: %s", mint[:6], exc)
                continue
            except Exception as exc:
                logger.info("Scanner skipped %s after retries: %s", mint[:6], exc)
                continue
            if token is None:
                continue
            reason = scanner_reject_reason(token, self.rules)
            if reason == INCOMPLETE or reason is None and token.mint_revoked is None:
                continue
            if reason:
                result.rejections.append({"symbol": token.symbol, "address": token.address, "reason": reason})
                continue
            result.candidates.append(token)
        return result

    async def _candidate_mints(self) -> list[str]:
        sources: list[tuple[str, str]] = [
            ("dexscreener boosts", DEXSCREENER_BOOSTS_TOP_URL),
            ("dexscreener latest boosts", DEXSCREENER_BOOSTS_URL),
            ("dexscreener profiles", DEXSCREENER_PROFILES_URL),
        ]
        if self.include_eth_base:
            sources.extend(
                [
                    ("geckoterminal eth", GECKOTERMINAL_TRENDING_URL.format(network="eth")),
                    ("geckoterminal base", GECKOTERMINAL_TRENDING_URL.format(network="base")),
                ]
            )
        found: list[str] = []
        for label, url in sources:
            try:
                payload = await self._get_json(url)
            except (TemporaryFetchError, PermanentFetchError) as exc:
                logger.info("%s unavailable: %s", label, exc)
                continue
            except Exception as exc:
                logger.info("%s unavailable: %s", label, exc)
                continue
            try:
                found.extend(parse_solana_mints(payload))
            except Exception as exc:
                logger.info("%s payload ignored: %s", label, exc)
        unique: list[str] = []
        seen: set[str] = set()
        for mint in found:
            if mint in seen:
                continue
            seen.add(mint)
            unique.append(mint)
        if unique:
            return unique
        for label, url in (
            ("dexscreener search", DEXSCREENER_SEARCH_URL),
            ("geckoterminal solana", GECKOTERMINAL_TRENDING_URL.format(network="solana")),
            ("coingecko trending", COINGECKO_TRENDING_URL),
        ):
            try:
                payload = await self._get_json(url)
            except (TemporaryFetchError, PermanentFetchError) as exc:
                logger.info("%s unavailable: %s", label, exc)
                continue
            try:
                unique.extend(parse_solana_mints(payload))
            except Exception as exc:
                logger.info("%s payload ignored: %s", label, exc)
        return unique

    async def _get_json(self, url: str) -> Any:
        """Retry timeouts and rate limits. DexScreener answers, but not always on the first try."""
        delay = 0.4
        last: Exception | None = None
        for attempt in range(self.fetch_attempts):
            try:
                return await self.http.get_json(url)
            except TemporaryFetchError as exc:
                last = exc
                if attempt + 1 == self.fetch_attempts:
                    break
                await asyncio.sleep(delay)
                delay *= 2
        if last is not None:
            raise last
        raise TemporaryFetchError("no response")

    async def _review(self, mint: str) -> TokenInfo | None:
        token = await self._market(mint)
        if token is None:
            return None
        report = await self._safety_report(mint)
        if report is None:
            token.mint_revoked = None
            token.freeze_revoked = None
            return token
        apply_rugcheck(token, report)
        token.source = "scanner"
        return token

    async def _market(self, mint: str) -> TokenInfo | None:
        urls = (
            DEXSCREENER_TOKEN_URL.format(mint=mint),
            "https://api.dexscreener.com/latest/dex/search?q=" + mint,
        )
        for url in urls:
            try:
                payload = await self._get_json(url)
            except (TemporaryFetchError, PermanentFetchError):
                continue
            token = token_info_from_dexscreener(payload, mint, max_age_seconds=None)
            if token is not None and token.price > 0:
                return token
        return None

    async def _safety_report(self, mint: str) -> dict | None:
        """The full report has mint and freeze authority. The summary does not.

        A mint we already checked is not downloaded again for six hours.
        """
        cached = self._reports.get(mint)
        if cached and time.time() - cached[0] < 6 * 3600:
            return cached[1]
        for url in (RUGCHECK_REPORT_URL.format(mint=mint), RUGCHECK_SUMMARY_URL.format(mint=mint)):
            try:
                payload = await self._get_json(url)
            except (TemporaryFetchError, PermanentFetchError):
                continue
            if isinstance(payload, dict) and ("mintAuthority" in payload or "freezeAuthority" in payload):
                self._reports[mint] = (time.time(), payload)
                if len(self._reports) > 200:
                    oldest = sorted(self._reports, key=lambda key: self._reports[key][0])[:100]
                    for key in oldest:
                        self._reports.pop(key, None)
                return payload
        return None
