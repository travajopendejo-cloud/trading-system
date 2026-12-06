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
OPENING_BUY = 2000.0
DIP_BUY = 2000.0
DIP_PRICE = 40_000.0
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
        self.store_getter = store_getter
        self.buys: list[dict] = []
        self.dip: dict | None = None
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
        self.dip = None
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
        self.dip = dict(saved["dip"]) if isinstance(saved.get("dip"), dict) else None
        self.started_at = saved.get("started_at")
        if saved.get("book_equity_at_start") is not None:
            self.book_equity_at_start = float(saved["book_equity_at_start"])
        self._upgrade_opening_buy()

    def opening_spend(self) -> float:
        """The deploy buy. A budget under $2,000 is used up by this one buy."""
        return round(min(OPENING_BUY, self.budget), 2)

    def monthly_spend(self) -> float:
        """Each later buy. A dip buy, once taken, is subtracted from this pool."""
        spent_monthly = sum(float(row["spent"]) for row in self.buys if not row.get("opening"))
        months_left = (BUYS - 1) - sum(1 for row in self.buys if not row.get("opening"))
        if months_left <= 0:
            return 0.0
        dip = float(self.dip["spent"]) if self.dip else 0.0
        pool = round(self.budget - self.opening_spend() - dip - spent_monthly, 2)
        if pool <= 0:
            return 0.0
        return round(pool / months_left, 2)

    def dip_spend(self) -> float:
        """Up to $2,000, taken from money not yet promised to the opening buy or past months."""
        spent_monthly = sum(float(row["spent"]) for row in self.buys if not row.get("opening"))
        left = round(self.budget - self.opening_spend() - spent_monthly, 2)
        if left <= 0:
            return 0.0
        return round(min(DIP_BUY, left), 2)

    def _upgrade_opening_buy(self) -> None:
        """An earlier equal twelfth, if it is the only buy, becomes the $2,000 start."""
        if len(self.buys) != 1:
            return
        first = self.buys[0]
        target = self.opening_spend()
        if abs(float(first.get("spent") or 0) - target) < 0.02:
            first["opening"] = True
            return
        old_slice = round(self.budget / BUYS, 2)
        if abs(float(first.get("spent") or 0) - old_slice) > 0.05:
            return
        price = float(first.get("price") or 0)
        if price <= 0:
            return
        paid = float(first.get("fill_price") or fill_price(price))
        first["spent"] = target
        first["btc"] = target / paid
        first["fill_price"] = round(paid, 8)
        first["opening"] = True
        self._save()

    def _save(self) -> None:
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        store.save_blob(
            BLOB,
            {
                "buys": self.buys,
                "dip": self.dip,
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
            if stale or mark is None or float(mark) <= 0:
                return None
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            now = now.astimezone(timezone.utc)
            month = month_key(now)
            price = float(mark)
            bought = None
            if not any(row.get("month") == month for row in self.buys) and len(self.buys) < BUYS:
                spent = self.opening_spend() if not self.buys else self.monthly_spend()
                if spent > 0:
                    bought = self._add_buy(price, spent, month, now, book_equity, opening=not self.buys)
            if self.dip is None and price <= DIP_PRICE:
                extra = self.dip_spend()
                if extra > 0:
                    self._add_dip(price, extra, now, book_equity)
                    if bought is None:
                        bought = self.dip
            return bought

    def _add_buy(self, price: float, spent: float, month: str, now: datetime, book_equity: float | None, opening: bool) -> dict:
        paid = fill_price(price)
        if self.started_at is None:
            self.started_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            if book_equity is not None and float(book_equity) > 0:
                self.book_equity_at_start = float(book_equity)
        row = {
            "month": month,
            "date": now.strftime("%Y-%m-%d"),
            "price": round(price, 8),
            "fill_price": round(paid, 8),
            "btc": spent / paid,
            "spent": spent,
            "opening": opening,
        }
        self.buys.append(row)
        self._save()
        return row

    def _add_dip(self, price: float, spent: float, now: datetime, book_equity: float | None) -> dict:
        paid = fill_price(price)
        if self.started_at is None:
            self.started_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            if book_equity is not None and float(book_equity) > 0:
                self.book_equity_at_start = float(book_equity)
        self.dip = {
            "date": now.strftime("%Y-%m-%d"),
            "price": round(price, 8),
            "fill_price": round(paid, 8),
            "btc": spent / paid,
            "spent": spent,
        }
        self._save()
        return self.dip

    def status(self, mark: float | None = None, book_equity: float | None = None) -> dict:
        with self._lock:
            self.load()
            buys = list(self.buys)
            dip = dict(self.dip) if self.dip else None
            started = self.started_at
            book_start = self.book_equity_at_start
        pieces = list(buys)
        if dip:
            pieces.append(dip)
        invested = round(sum(float(row["spent"]) for row in pieces), 2)
        btc = sum(float(row["btc"]) for row in pieces)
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
            "opening_buy": self.opening_spend(),
            "monthly_buy": self.monthly_spend(),
            "opening_capped": self.opening_spend() < OPENING_BUY,
            "dip_done": dip is not None,
            "dip_price": None if dip is None else dip.get("price"),
            "dip_spent": None if dip is None else dip.get("spent"),
            "dip_text": (
                f"Dip buy at $40k: done at ${float(dip['price']):,.2f}."
                if dip
                else "Dip buy at $40k: waiting."
            ),
            "buys_done": len(buys),
            "buys_planned": 1 if self.monthly_spend() <= 0 else BUYS,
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
                "The first buy is a larger starting buy. Later buys are equal and smaller. It never sells."
            ),
        }
