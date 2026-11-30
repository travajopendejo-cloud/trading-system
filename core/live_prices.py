"""Latest public spot prices. A failed lookup leaves the caller's last price in place."""

from __future__ import annotations

import json
import time
import urllib.request

PRICE_URL = "https://data-api.binance.vision/api/v3/ticker/price"
_CACHE: dict[str, tuple[float, float]] = {}
_TTL = 30.0


def latest_price(symbol: str, fallback: float | None = None) -> float | None:
    now = time.time()
    cached = _CACHE.get(symbol)
    if cached and now - cached[0] < _TTL:
        return cached[1]
    url = PRICE_URL + "?symbol=" + symbol
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "trading-system", "Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode())
        price = float(payload["price"])
    except Exception:
        return fallback
    if price <= 0:
        return fallback
    _CACHE[symbol] = (now, price)
    return price
