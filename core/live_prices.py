"""Live public marks for the paper bots.

Hyperliquid allMids is the first source. Coinbase, then Binance's public
data site, fills any coin that source missed. A failed fetch keeps the last
good price and marks it stale. An entry price is never used as a mark.
"""

from __future__ import annotations

import json
import time
import urllib.request

HL_URL = "https://api.hyperliquid.xyz/info"
COINBASE_URL = "https://api.coinbase.com/v2/prices/{pair}/spot"
BINANCE_URL = "https://data-api.binance.vision/api/v3/ticker/price"

COINS = ("BTC", "ETH", "SOL", "HYPE")
_TTL = 60.0
_BOOK: dict[str, dict] = {}
_FRESH: set[str] = set()
_FETCHED_AT = 0.0


def coin_for(symbol: str) -> str | None:
    """BTCUSDT, BTC/USDT, and BTC-USD all name the same coin."""
    text = str(symbol or "").upper().replace(" ", "")
    if not text:
        return None
    text = text.split(":")[0]
    if "/" in text:
        text = text.split("/", 1)[0]
    elif "-" in text:
        text = text.split("-", 1)[0]
    elif text.endswith("USDT"):
        text = text[: -4]
    elif text.endswith("USD"):
        text = text[: -3]
    if text in COINS:
        return text
    return None


def _mid_from_book(payload: dict) -> float:
    levels = payload.get("levels") or []
    bids = levels[0] if len(levels) > 0 else []
    asks = levels[1] if len(levels) > 1 else []
    try:
        bid = float(bids[0]["px"]) if bids else 0.0
        ask = float(asks[0]["px"]) if asks else 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        return 0.0
    if bid > 0 and ask > 0:
        return (bid + ask) / 2.0
    return bid or ask


def fetch_all_mids() -> dict[str, float]:
    """Hyperliquid mids for the four coins.

    allMids sends every market on the exchange. A top-of-book read for each
    coin is the same price at a small fraction of the bytes.
    """
    from core.outbound import post_json

    found: dict[str, float] = {}
    for coin in COINS:
        try:
            payload = post_json(HL_URL, {"type": "l2Book", "coin": coin}, timeout=8)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        price = _mid_from_book(payload)
        if price > 0:
            found[coin] = price
    return found


def fetch_fallback(coin: str) -> float | None:
    """Coinbase spot, then Binance's public ticker. None when both miss."""
    pair = f"{coin}-USD"
    try:
        from core.outbound import read_http

        request = urllib.request.Request(
            COINBASE_URL.format(pair=pair),
            headers={"User-Agent": "trading-system", "Accept": "application/json"},
        )
        payload = json.loads(read_http(request, 8).decode() or "null")
        price = float((payload.get("data") or {}).get("amount") or 0)
        if price > 0:
            return price
    except Exception:
        pass
    try:
        from core.outbound import read_http

        request = urllib.request.Request(
            f"{BINANCE_URL}?symbol={coin}USDT",
            headers={"User-Agent": "trading-system", "Accept": "application/json"},
        )
        payload = json.loads(read_http(request, 8).decode() or "null")
        price = float(payload.get("price") or 0)
        if price > 0:
            return price
    except Exception:
        return None
    return None


def refresh(force: bool = False) -> None:
    """Fill the book. Coins that fail this round keep whatever price they had."""
    global _FETCHED_AT, _FRESH
    now = time.time()
    if not force and _FETCHED_AT and now - _FETCHED_AT < _TTL:
        return
    try:
        mids = fetch_all_mids() or {}
    except Exception:
        mids = {}
    fresh: set[str] = set()
    for coin in COINS:
        price = 0.0
        source = "hyperliquid"
        try:
            price = float(mids.get(coin) or 0)
        except (TypeError, ValueError):
            price = 0.0
        if price <= 0:
            source = "fallback"
            try:
                fallback = fetch_fallback(coin)
                price = float(fallback or 0)
            except Exception:
                price = 0.0
        if price > 0:
            _BOOK[coin] = {"price": price, "at": now, "source": source}
            fresh.add(coin)
    _FRESH = fresh
    _FETCHED_AT = now


def cached_quote(symbol: str) -> dict:
    """The mark already in memory. This does not download anything."""
    coin = coin_for(symbol)
    if coin is None:
        return {"price": None, "stale": True, "price_age_seconds": None, "source": None}
    row = _BOOK.get(coin)
    if not row:
        return {"price": None, "stale": True, "price_age_seconds": None, "source": None}
    age = max(0, int(time.time() - float(row["at"])))
    return {
        "price": float(row["price"]),
        "stale": coin not in _FRESH,
        "price_age_seconds": age,
        "source": row.get("source"),
    }


def quote(symbol: str) -> dict:
    """The last good mark. stale is true when this round did not refresh it."""
    refresh()
    return cached_quote(symbol)


def export_marks() -> dict:
    """The last good prices, so a restart does not have to use the entry."""
    coins = {}
    for coin, row in _BOOK.items():
        coins[coin] = {"price": row["price"], "at": row["at"], "source": row.get("source")}
    return {"coins": coins}


def restore_marks(payload: dict | None) -> None:
    """Load saved marks as stale until the next successful fetch."""
    global _FRESH
    if not isinstance(payload, dict):
        return
    for coin, row in (payload.get("coins") or {}).items():
        if coin not in COINS or not isinstance(row, dict):
            continue
        try:
            price = float(row.get("price") or 0)
            stamp = float(row.get("at") or 0)
        except (TypeError, ValueError):
            continue
        if price <= 0 or stamp <= 0:
            continue
        _BOOK[coin] = {"price": price, "at": stamp, "source": row.get("source") or "saved"}
    _FRESH = set()


def latest_price(symbol: str, fallback: float | None = None) -> float | None:
    """The live mark only. The fallback argument is ignored on purpose."""
    del fallback
    return quote(symbol)["price"]
