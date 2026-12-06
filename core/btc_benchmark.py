"""Paper monthly Bitcoin buyer. A yardstick only.

It spends the account's starting dollars in twelve equal buys and never sells.
It does not change portfolio equity, the drawdown brake, or the desk.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Callable

# Same entry cost as the live trend book: 0.10% fee plus 0.20% slippage.
FEE = 0.001
SLIPPAGE = 0.002
COST = FEE + SLIPPAGE
BUYS = 12
BLOB = "btc_benchmark"


def month_key(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m")


def fill_price(mark: float) -> float:
    """A buy is filled a little worse than the mark."""
    return float(mark) * (1.0 + COST)


class MonthlyBtcBuyer:
    def __init__(self, budget: float, store_getter: Callable[[], Any] | None = None) -> None:
        self.budget = float(budget)
        self.slice = self.budget / BUYS
        self.store_getter = store_getter
        self.buys: list[dict] = []
        self.started_at: str | None = None
        self.book_equity_at_start: float | None = None
        self._loaded = False
        self._loaded_store: Any = None
        self._lock = threading.Lock()

    def load(self) -> None:
        store = self.store_getter() if self.store_getter else None
        if self._loaded and store is self._loaded_store:
            return
        self.buys = []
        self.started_at = None
        self.book_equity_at_start = None
        self._loaded = True
        self._loaded_store = store
        if store is None:
            return
        saved = store.load_blob(BLOB)
        if not isinstance(saved, dict):
            return
        self.buys = [dict(row) for row in (saved.get("buys") or []) if isinstance(row, dict)]
        self.started_at = saved.get("started_at")
        if saved.get("book_equity_at_start") is not None:
            self.book_equity_at_start = float(saved["book_equity_at_start"])

    def _save(self) -> None:
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        store.save_blob(
            BLOB,
            {
                "buys": self.buys,
                "started_at": self.started_at,
                "book_equity_at_start": self.book_equity_at_start,
                "budget": self.budget,
            },
        )

    def maybe_buy(self, mark: float | None, stale: bool, now: datetime, book_equity: float | None = None) -> dict | None:
        """Buy this month's slice once. A stale mark waits for the next tick."""
        with self._lock:
            self.load()
            if (
                self.started_at
                and self.book_equity_at_start is None
                and book_equity is not None
                and float(book_equity) > 0
            ):
                self.book_equity_at_start = float(book_equity)
                self._save()
            if len(self.buys) >= BUYS:
                return None
            if stale or mark is None or float(mark) <= 0:
                return None
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            now = now.astimezone(timezone.utc)
            month = month_key(now)
            if any(row.get("month") == month for row in self.buys):
                return None
            price = float(mark)
            paid = fill_price(price)
            spent = round(self.slice, 2)
            btc = spent / paid
            if self.started_at is None:
                self.started_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
                if book_equity is not None and float(book_equity) > 0:
                    self.book_equity_at_start = float(book_equity)
            row = {
                "month": month,
                "date": now.strftime("%Y-%m-%d"),
                "price": round(price, 8),
                "fill_price": round(paid, 8),
                "btc": btc,
                "spent": spent,
            }
            self.buys.append(row)
            self._save()
            return row

    def status(self, mark: float | None = None, book_equity: float | None = None) -> dict:
        with self._lock:
            self.load()
            buys = list(self.buys)
            started = self.started_at
            book_start = self.book_equity_at_start
        invested = round(sum(float(row["spent"]) for row in buys), 2)
        btc = sum(float(row["btc"]) for row in buys)
        average = (invested / btc) if btc > 0 else None
        value = None if mark is None or float(mark) <= 0 or btc <= 0 else btc * float(mark)
        return_pct = None
        if value is not None and invested > 0:
            return_pct = (value / invested - 1.0) * 100.0
        book_return = None
        if book_start and book_equity is not None and float(book_start) > 0:
            book_return = (float(book_equity) / float(book_start) - 1.0) * 100.0
        return {
            "label": "Paper monthly Bitcoin buyer",
            "budget": round(self.budget, 2),
            "monthly_buy": round(self.slice, 2),
            "buys_done": len(buys),
            "buys_planned": BUYS,
            "invested": invested,
            "btc": round(btc, 8),
            "average_price": None if average is None else round(average, 2),
            "mark": None if mark is None else round(float(mark), 2),
            "value": None if value is None else round(value, 2),
            "return_pct": None if return_pct is None else round(return_pct, 2),
            "book_return_pct": None if book_return is None else round(book_return, 2),
            "started_at": started,
            "book_equity_at_start": None if book_start is None else round(book_start, 2),
            "cost": "0.10% fee plus 0.20% slippage, the same as the trend book",
            "buys": buys,
            "note": (
                "Yardstick only. This pot is not part of the trading account, "
                "so it does not change equity, drawdown, or the risk brakes. "
                "It buys once a month and never sells."
            ),
        }
