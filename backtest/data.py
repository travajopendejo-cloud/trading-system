"""Daily Binance spot candles, cached as CSV. No API key."""

from __future__ import annotations

import csv
import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PUBLIC_KLINE_URL = "https://data-api.binance.vision/api/v3/klines"
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "klines"

# Listing dates used only as a download start. HYPE is discovered from the API.
STARTS = {
    "BTCUSDT": "2017-08-17",
    "ETHUSDT": "2017-08-17",
    "SOLUSDT": "2020-08-11",
    "HYPEUSDT": "2024-01-01",
}


def _ms(day: str) -> int:
    moment = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def fetch_daily(symbol: str, start: str, end: str | None = None) -> list[dict[str, float | str]]:
    """Download daily candles from start through end, inclusive when end is set."""
    cursor = _ms(start)
    stop = _ms(end) + 86_400_000 if end else None
    rows: list[dict[str, float | str]] = []
    while True:
        query = {"symbol": symbol, "interval": "1d", "startTime": cursor, "limit": 1000}
        if stop is not None:
            query["endTime"] = stop
        url = PUBLIC_KLINE_URL + "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(url, headers={"User-Agent": "trading-system", "Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode())
        if not isinstance(payload, list) or not payload:
            break
        for item in payload:
            stamp = int(item[0])
            if stop is not None and stamp > stop:
                continue
            day = datetime.fromtimestamp(stamp / 1000, timezone.utc).strftime("%Y-%m-%d")
            rows.append(
                {
                    "date": day,
                    "open": float(item[1]),
                    "high": float(item[2]),
                    "low": float(item[3]),
                    "close": float(item[4]),
                    "volume": float(item[5]),
                }
            )
        cursor = int(payload[-1][0]) + 86_400_000
        if len(payload) < 1000:
            break
        if stop is not None and cursor > stop:
            break
    deduped = {row["date"]: row for row in rows}
    return [deduped[day] for day in sorted(deduped)]


def cache_path(symbol: str) -> Path:
    return CACHE_DIR / f"{symbol}_1d.csv"


def save_csv(symbol: str, rows: list[dict]) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = cache_path(symbol)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["date", "open", "high", "low", "close", "volume"])
        writer.writeheader()
        writer.writerows(rows)
    return path


def load_csv(symbol: str) -> list[dict]:
    path = cache_path(symbol)
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    parsed = []
    for row in rows:
        parsed.append(
            {
                "date": row["date"],
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
            }
        )
    return parsed


def frame_from_rows(rows: list[dict], start: str | None = None, end: str | None = None) -> dict[str, list]:
    chosen = [
        row
        for row in rows
        if (start is None or row["date"] >= start) and (end is None or row["date"] <= end)
    ]
    return {
        "date": [row["date"] for row in chosen],
        "high": [row["high"] for row in chosen],
        "low": [row["low"] for row in chosen],
        "close": [row["close"] for row in chosen],
    }


def merge_daily(rows: list[dict], extra: list[dict]) -> list[dict]:
    """One row per date. A later row replaces an older one for the same day."""
    by_date = {row["date"]: row for row in rows}
    for row in extra:
        by_date[row["date"]] = row
    return [by_date[day] for day in sorted(by_date)]


def extend_recent(
    symbol: str,
    rows: list[dict],
    today: str | None = None,
    fetch=None,
) -> list[dict]:
    """Append completed daily bars after the cache. A failed fetch keeps the old rows.

    Today's candle is still forming, so it is left out. The 200-day average then
    uses the newest finished close, not a price from the day the file was saved.
    """
    if not rows:
        return rows
    day = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    last = str(rows[-1]["date"])
    if last >= day:
        return rows
    loader = fetch or fetch_recent_daily
    try:
        extra = loader(symbol, last) or []
    except Exception:
        return rows
    fresh = [row for row in extra if str(row.get("date") or "") > last and str(row.get("date") or "") < day]
    if not fresh:
        return rows
    return merge_daily(rows, fresh)


def fetch_recent_daily(symbol: str, start: str) -> list[dict]:
    """Newest daily bars. Binance first, then Hyperliquid, then Coinbase."""
    try:
        rows = fetch_daily(symbol, start)
        if rows:
            return rows
    except Exception:
        pass
    coin = symbol[:-4] if symbol.endswith("USDT") else symbol
    try:
        rows = _hyperliquid_daily(coin, start)
        if rows:
            return rows
    except Exception:
        pass
    try:
        return _coinbase_daily(coin, start)
    except Exception:
        return []


def _hyperliquid_daily(coin: str, start: str) -> list[dict]:
    end = int(datetime.now(timezone.utc).timestamp() * 1000)
    body = {
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": "1d", "startTime": _ms(start), "endTime": end},
    }
    request = urllib.request.Request(
        "https://api.hyperliquid.xyz/info",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "trading-system"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read().decode())
    rows = []
    if not isinstance(payload, list):
        return rows
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            stamp = int(item["t"])
            rows.append(
                {
                    "date": datetime.fromtimestamp(stamp / 1000, timezone.utc).strftime("%Y-%m-%d"),
                    "open": float(item["o"]),
                    "high": float(item["h"]),
                    "low": float(item["l"]),
                    "close": float(item["c"]),
                    "volume": float(item.get("v") or 0),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return rows


def _coinbase_daily(coin: str, start: str) -> list[dict]:
    start_at = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    query = urllib.parse.urlencode(
        {
            "granularity": 86400,
            "start": start_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    request = urllib.request.Request(
        f"https://api.exchange.coinbase.com/products/{coin}-USD/candles?{query}",
        headers={"User-Agent": "trading-system", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read().decode())
    rows = []
    if not isinstance(payload, list):
        return rows
    for item in payload:
        if not isinstance(item, (list, tuple)) or len(item) < 6:
            continue
        try:
            stamp = int(item[0])
            rows.append(
                {
                    "date": datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d"),
                    "open": float(item[3]),
                    "high": float(item[2]),
                    "low": float(item[1]),
                    "close": float(item[4]),
                    "volume": float(item[5]),
                }
            )
        except (TypeError, ValueError):
            continue
    return rows


def ensure_cache(
    symbols: dict[str, str] | None = None,
    refresh: bool = False,
    catch_up: bool = False,
) -> dict[str, list[dict]]:
    """Load cached daily candles, downloading any symbol that is missing.

    catch_up appends completed days after the saved file. Backtests leave it
    off so a saved run keeps the same history.
    """
    wanted = symbols or STARTS
    loaded = {}
    for symbol, start in wanted.items():
        path = cache_path(symbol)
        if path.exists() and not refresh:
            rows = load_csv(symbol)
            if catch_up:
                extended = extend_recent(symbol, rows)
                if extended and (not rows or extended[-1]["date"] != rows[-1]["date"]):
                    save_csv(symbol, extended)
                    rows = extended
            loaded[symbol] = rows
            continue
        rows = fetch_daily(symbol, start)
        if not rows:
            raise RuntimeError(f"No daily candles downloaded for {symbol}")
        save_csv(symbol, rows)
        loaded[symbol] = rows
    return loaded
