"""Paper long-term stock pot. A yardstick only.

Twelve buys, each split evenly across the configured tickers. It never sells,
and it never changes the crypto account. Prices come from Yahoo's public daily
chart. Missing names are retried until 16:30 Eastern. A full book is
refreshed at most three times.
"""

from __future__ import annotations

import threading
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import yaml

from core.outbound import read_http

BUDGET = 10_000.0
BUYS = 12
FEE = 0.0005
SLIPPAGE = 0.0005
COST = FEE + SLIPPAGE
BLOB = "stock_benchmark"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=5d"
EASTERN = ZoneInfo("America/New_York")
OPEN = time(9, 30)
FETCH_UNTIL = time(16, 30)
MAX_FETCHES = 3
FETCH_GAP = timedelta(hours=3)
# Missing names are retried for the whole session. A small attempt cap used to
# stop about sixteen minutes after the open, so a name that showed up later
# never got bought.
INCOMPLETE_GAP = timedelta(minutes=2)

# NYSE full closures. A Congress sleeve can be a later change; this list is only
# so a buy does not land on a day the exchange is shut.
HOLIDAYS = {
    date(2026, 1, 1),
    date(2026, 1, 19),
    date(2026, 2, 16),
    date(2026, 4, 3),
    date(2026, 5, 25),
    date(2026, 6, 19),
    date(2026, 7, 3),
    date(2026, 9, 7),
    date(2026, 11, 26),
    date(2026, 12, 25),
    date(2027, 1, 1),
    date(2027, 1, 18),
    date(2027, 2, 15),
    date(2027, 3, 26),
    date(2027, 5, 31),
    date(2027, 6, 18),
    date(2027, 7, 5),
    date(2027, 9, 6),
    date(2027, 11, 25),
    date(2027, 12, 24),
    date(2028, 1, 17),
    date(2028, 2, 21),
    date(2028, 5, 29),
    date(2028, 6, 19),
    date(2028, 7, 4),
    date(2028, 9, 4),
    date(2028, 11, 23),
    date(2028, 12, 25),
}


def load_stock_config(path: str | None = None) -> dict:
    file = Path(path or Path(__file__).resolve().parent.parent / "config" / "stocks.yaml")
    with file.open(encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}
    tickers = []
    for row in loaded.get("tickers") or []:
        if not isinstance(row, dict) or not row.get("symbol"):
            continue
        tickers.append({"symbol": str(row["symbol"]).upper(), "name": str(row.get("name") or row["symbol"])})
    return {
        "budget": float(loaded.get("budget") or BUDGET),
        "buys": int(loaded.get("buys") or BUYS),
        "fee_rate": float(loaded.get("fee_rate") if loaded.get("fee_rate") is not None else FEE),
        "slippage_rate": float(loaded.get("slippage_rate") if loaded.get("slippage_rate") is not None else SLIPPAGE),
        "tickers": tickers,
    }


def in_new_york(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(EASTERN)


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in HOLIDAYS


def first_trading_day(year: int, month: int) -> date:
    day = date(year, month, 1)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def session_open(moment: datetime) -> bool:
    """True after 9:30 Eastern on a day the exchange is open."""
    local = in_new_york(moment)
    return is_trading_day(local.date()) and local.time() >= OPEN


def unix_seconds(value: Any) -> int:
    """Yahoo usually sends seconds. A millisecond stamp must not be thrown away."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if number > 10**12:
        number = number / 1000.0
    if number <= 0:
        return 0
    return int(number)


def quote_is_for_session(as_of: int, now: datetime) -> bool:
    """A Friday close is not Monday's open. The print has to be from today's session."""
    local_now = in_new_york(now)
    if not session_open(now):
        return False
    seconds = unix_seconds(as_of)
    if seconds <= 0:
        return False
    try:
        stamped = datetime.fromtimestamp(seconds, timezone.utc).astimezone(EASTERN)
    except (OverflowError, OSError, ValueError):
        return False
    if stamped.date() != local_now.date() or not is_trading_day(stamped.date()):
        return False
    return stamped.time() >= OPEN


def _last_daily_close(chart: dict) -> tuple[float, int]:
    """The newest daily bar, when the meta block has no usable price."""
    timestamps = chart.get("timestamp") or []
    quotes = ((chart.get("indicators") or {}).get("quote") or [{}])
    closes = quotes[0].get("close") if quotes and isinstance(quotes[0], dict) else None
    if not isinstance(timestamps, list) or not isinstance(closes, list):
        return 0.0, 0
    for raw_time, raw_close in zip(reversed(timestamps), reversed(closes)):
        price = 0.0
        try:
            price = float(raw_close or 0)
        except (TypeError, ValueError):
            price = 0.0
        as_of = unix_seconds(raw_time)
        if price > 0 and as_of > 0:
            return price, as_of
    return 0.0, 0


def parse_yahoo_chart(payload: Any, symbol: str) -> dict | None:
    result = ((payload or {}).get("chart") or {}).get("result") or []
    if not result or not isinstance(result[0], dict):
        return None
    chart = result[0]
    meta = chart.get("meta") or {}
    try:
        price = float(meta.get("regularMarketPrice") or 0)
    except (TypeError, ValueError):
        price = 0.0
    as_of = unix_seconds(meta.get("regularMarketTime"))
    if price <= 0 or as_of <= 0:
        bar_price, bar_time = _last_daily_close(chart)
        price = price if price > 0 else bar_price
        as_of = as_of if as_of > 0 else bar_time
    if price <= 0 or as_of <= 0:
        return None
    return {"symbol": symbol.upper(), "price": price, "as_of": as_of}


def _fetch_one_chart(symbol: str) -> dict | None:
    import json
    import urllib.request

    request = urllib.request.Request(
        YAHOO.format(symbol=symbol),
        headers={"User-Agent": "trading-system", "Accept": "application/json"},
    )
    payload = json.loads(read_http(request, 8).decode() or "null")
    return parse_yahoo_chart(payload, symbol)


def fetch_yahoo(symbols: list[str]) -> dict[str, dict]:
    """One small daily chart per ticker. A failed name is tried once more."""
    found = {}
    for symbol in symbols:
        row = None
        for _attempt in (1, 2):
            try:
                row = _fetch_one_chart(symbol)
            except Exception:
                row = None
            if row:
                break
        if row:
            found[symbol.upper()] = row
    return found


class StockPot:
    def __init__(
        self,
        budget: float,
        tickers: list[dict],
        store_getter: Callable[[], Any] | None = None,
        fetch: Callable[[list[str]], dict] | None = None,
        buys: int = BUYS,
        cost: float = COST,
    ) -> None:
        self.budget = float(budget)
        self.tickers = list(tickers)
        self.planned = int(buys)
        self.cost = float(cost)
        self.store_getter = store_getter
        self.fetch = fetch or fetch_yahoo
        self.rows: list[dict] = []
        self.cache: dict = {}
        self.started_at: str | None = None
        self._loaded = False
        self._loaded_store: Any = None
        self._lock = threading.Lock()

    def load(self) -> None:
        store = self.store_getter() if self.store_getter else None
        if self._loaded and store is self._loaded_store:
            return
        self.rows = []
        self.cache = {}
        self.started_at = None
        self._loaded = True
        self._loaded_store = store
        if store is None:
            return
        saved = store.load_blob(BLOB)
        if not isinstance(saved, dict):
            return
        self.rows = [dict(row) for row in (saved.get("buys") or []) if isinstance(row, dict)]
        self.cache = dict(saved.get("cache") or {})
        self.started_at = saved.get("started_at")

    def _save(self) -> None:
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        store.save_blob(
            BLOB,
            {"buys": self.rows, "cache": self.cache, "started_at": self.started_at, "budget": self.budget},
        )

    def _months(self) -> list[str]:
        return sorted({str(row.get("month")) for row in self.rows if row.get("month")})

    def due_month(self, now: datetime) -> str | None:
        """The month that may buy right now, or nothing."""
        if not session_open(now):
            return None
        if len(self._months()) >= self.planned:
            return None
        local = in_new_york(now)
        month = local.strftime("%Y-%m")
        done = set(self._months())
        if month in done:
            return None
        if not done:
            return month
        if local.date() < first_trading_day(local.year, local.month):
            return None
        last = max(done)
        if month <= last:
            return None
        return month

    def _session_quote(self, symbol: str, now: datetime) -> dict | None:
        row = (self.cache.get("quotes") or {}).get(symbol)
        if not row or not quote_is_for_session(int(row.get("as_of") or 0), now):
            return None
        return row

    def _fresh(self, now: datetime) -> dict[str, dict] | None:
        """Quotes for every ticker from today's session, or None when any is missing."""
        quotes = {}
        for ticker in self.tickers:
            row = self._session_quote(ticker["symbol"], now)
            if row is None:
                return None
            quotes[ticker["symbol"]] = row
        return quotes

    def _maybe_fetch(self, now: datetime) -> None:
        local = in_new_york(now)
        if not is_trading_day(local.date()):
            return
        if local.time() < OPEN or local.time() > FETCH_UNTIL:
            return
        day = local.date().isoformat()
        if self.cache.get("day") != day:
            self.cache = {"day": day, "fetches": 0, "quotes": {}}
        symbols = [ticker["symbol"] for ticker in self.tickers]
        missing = [symbol for symbol in symbols if self._session_quote(symbol, now) is None]
        # Once every name has today's open, later refreshes stay on the slow cap.
        # Until then, keep asking through 16:30 Eastern. There is no attempt cap:
        # eight tries used to stop the book about sixteen minutes after the open.
        if missing:
            gap = INCOMPLETE_GAP
            requested = missing
        else:
            if int(self.cache.get("fetches") or 0) >= MAX_FETCHES:
                return
            gap = FETCH_GAP
            requested = symbols
        fetched_at = self.cache.get("fetched_at")
        if fetched_at:
            try:
                previous = datetime.fromisoformat(str(fetched_at))
                if previous.tzinfo is None:
                    previous = previous.replace(tzinfo=timezone.utc)
                if now.astimezone(timezone.utc) - previous.astimezone(timezone.utc) < gap:
                    return
            except ValueError:
                pass
        try:
            found = self.fetch(requested) or {}
        except Exception:
            found = {}
        self.cache["fetches"] = int(self.cache.get("fetches") or 0) + 1
        self.cache["fetched_at"] = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        quotes = dict(self.cache.get("quotes") or {})
        for symbol, row in found.items():
            if isinstance(row, dict) and row.get("price"):
                quotes[str(symbol).upper()] = {
                    "price": float(row["price"]),
                    "as_of": unix_seconds(row.get("as_of")),
                }
        self.cache["quotes"] = quotes
        self._save()

    def tick(self, now: datetime | None = None) -> dict | None:
        """Buy this month's slice once, if the session is open and every price is from today."""
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        with self._lock:
            self.load()
            self._maybe_fetch(moment)
            month = self.due_month(moment)
            if month is None:
                return None
            quotes = self._fresh(moment)
            if not quotes:
                return None
            return self._buy(month, quotes, moment)

    def _buy(self, month: str, quotes: dict[str, dict], now: datetime) -> dict:
        if self.started_at is None:
            self.started_at = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        slice_usd = self.budget / self.planned
        share = slice_usd / len(self.tickers)
        day = in_new_york(now).strftime("%Y-%m-%d")
        made = []
        for ticker in self.tickers:
            symbol = ticker["symbol"]
            price = float(quotes[symbol]["price"])
            paid = price * (1.0 + self.cost)
            spent = round(share, 2)
            self.rows.append(
                {
                    "month": month,
                    "symbol": symbol,
                    "date": day,
                    "price": round(price, 4),
                    "fill_price": round(paid, 4),
                    "shares": spent / paid,
                    "spent": spent,
                }
            )
            made.append(symbol)
        self._save()
        return {"month": month, "symbols": made}

    def status(self, now: datetime | None = None) -> dict:
        moment = now or datetime.now(timezone.utc)
        with self._lock:
            self.load()
            rows = list(self.rows)
            quotes = dict((self.cache.get("quotes") or {}))
            started = self.started_at
            months = self._months()
        names = {ticker["symbol"]: ticker["name"] for ticker in self.tickers}
        holdings = []
        invested = 0.0
        value = 0.0
        valued = True
        for ticker in self.tickers:
            symbol = ticker["symbol"]
            mine = [row for row in rows if row.get("symbol") == symbol]
            spent = sum(float(row["spent"]) for row in mine)
            shares = sum(float(row["shares"]) for row in mine)
            invested += spent
            average = (spent / shares) if shares > 0 else None
            quote = quotes.get(symbol) or {}
            price = quote.get("price")
            fresh = bool(price) and quote_is_for_session(int(quote.get("as_of") or 0), moment)
            holding_value = None
            if price and shares > 0:
                holding_value = shares * float(price)
                value += holding_value
            else:
                valued = False
            ret = None
            if holding_value is not None and spent > 0:
                ret = (holding_value / spent - 1.0) * 100.0
            holdings.append(
                {
                    "symbol": symbol,
                    "name": names.get(symbol, symbol),
                    "shares": round(shares, 6),
                    "average_price": None if average is None else round(average, 4),
                    "price": None if not price else round(float(price), 4),
                    "value": None if holding_value is None else round(holding_value, 2),
                    "return_pct": None if ret is None else round(ret, 2),
                    "stale": not fresh,
                }
            )
        pot_return = (value / invested - 1.0) * 100.0 if valued and invested > 0 else None
        if len(months) >= self.planned:
            nxt = "All 12 buys are done."
        elif not months:
            local = in_new_york(moment)
            if session_open(moment):
                nxt = "The first buy is due this US session, once every ticker has a price from today's open."
            elif is_trading_day(local.date()) and local.time() < OPEN:
                nxt = "The first buy waits for today's US open at 9:30 Eastern."
            else:
                nxt = "The first buy waits for the next US regular session. A weekend quote is not used, so that is Monday's open at the earliest."
        else:
            last = max(months)
            year, month_num = int(last[:4]), int(last[5:7])
            month_num += 1
            if month_num == 13:
                year, month_num = year + 1, 1
            nxt = f"Next buy is the first US trading day of {year:04d}-{month_num:02d} ({first_trading_day(year, month_num).isoformat()})."
        return {
            "label": "Paper long-term stock pot",
            "budget": round(self.budget, 2),
            "tickers": [ticker["symbol"] for ticker in self.tickers],
            "share": round(1 / len(self.tickers), 4) if self.tickers else None,
            "buys_done": len(months),
            "buys_planned": self.planned,
            "invested": round(invested, 2),
            "value": round(value, 2) if valued and invested > 0 else None,
            "return_pct": None if pot_return is None else round(pot_return, 2),
            "holdings": holdings,
            "started_at": started,
            "next_buy": nxt,
            "source": "Yahoo Finance daily chart",
            "delayed": "US prices may be delayed.",
            "cost": "0.05% fee plus 0.05% slippage",
            "note": (
                "Yardstick only. This pot is not part of the crypto account, "
                "so it does not change equity, drawdown, or the risk brakes. "
                "It buys and holds. US prices may be delayed."
            ),
        }
