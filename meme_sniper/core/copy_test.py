"""Paper measurement of meme-wallet copies. This is not live copying.

The book is its own $100. It does not spend the scanner's $200, and it does
not turn wallet_copy on. A fill is the first price we see after the wallet's
swap, made 2% worse.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable

COPY_TEST_CAPITAL = 100.0
COPY_TEST_SIZE_USD = 10.0
COPY_TEST_MAX_OPEN = 10
COPY_TEST_COST = 0.02
COPY_TEST_STOP = 0.50
COPY_TEST_HOLD = timedelta(hours=24)

COPY_TEST_WALLETS: list[dict[str, str]] = [
    {"name": "Decu", "address": "4vw54BmAogeRV3vPKWyFet5yf8DTLcREzdSzx4rw9Ud9"},
    {"name": "Trunoest", "address": "ardinRsN1mNYVeoJWTBsWeYeXvuR9UUDGMsCDKpb6AT"},
    {"name": "Cented", "address": "CyaE1VxvBrahnPWkqm5VsdCvyS2QmNht2UFrKJHga54o"},
    {"name": "Cap", "address": "CAPn1yH4oSywsxGU456jfgTrSSUidf9jgeAnHceNUJdw"},
    {"name": "Johnson", "address": "J9TYAsWWidbrcZybmLSfrLzryANf4CgJBLdvwdGuC8MB"},
    {"name": "Numero", "address": "A3W8psibkTUvjxs4LRscbnjux6TFDXdvD4m4GsGpQ2KJ"},
]


def fill_price(price: float, side: str, cost: float = COPY_TEST_COST) -> float:
    """Buy a little higher and sell a little lower than the price we saw."""
    if side == "buy":
        return float(price) * (1.0 + cost)
    return float(price) * (1.0 - cost)


def latency_seconds(wallet_time: datetime, our_time: datetime) -> float:
    return max(0.0, (our_time - wallet_time).total_seconds())


def slippage_pct(wallet_price: float, our_price: float) -> float:
    if wallet_price <= 0:
        return 0.0
    return (float(our_price) - float(wallet_price)) / float(wallet_price) * 100.0


def return_pct(entry: float, exit_price: float) -> float:
    if entry <= 0:
        return 0.0
    return (float(exit_price) - float(entry)) / float(entry) * 100.0


def median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _stamp(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CopyBook:
    """One $100 paper bucket used only to measure copy speed and result."""

    def __init__(self, store_getter: Callable[[], Any] | None = None) -> None:
        self.capital = COPY_TEST_CAPITAL
        self.positions: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.skipped: list[dict[str, str]] = []
        self.store_getter = store_getter

    def _key(self, wallet: str, token: str) -> str:
        return f"{wallet}|{token}"

    def open_copy(
        self,
        *,
        wallet: str,
        wallet_address: str,
        token: str,
        symbol: str,
        wallet_time: datetime,
        wallet_price: float,
        observed_price: float,
        observed_time: datetime,
        signature: str = "",
    ) -> dict[str, Any] | None:
        if observed_price <= 0 or wallet_price <= 0:
            self._skip(symbol, "No price after the wallet buy")
            return None
        if len(self.positions) >= COPY_TEST_MAX_OPEN:
            self._skip(symbol, "Copy test already has 10 open paper positions")
            return None
        if self.capital + 1e-9 < COPY_TEST_SIZE_USD:
            self._skip(symbol, "Copy test paper bucket is empty")
            return None
        key = self._key(wallet_address, token)
        if key in self.positions:
            return None
        our_price = fill_price(observed_price, "buy")
        coins = COPY_TEST_SIZE_USD / our_price
        self.capital -= COPY_TEST_SIZE_USD
        row = {
            "wallet": wallet,
            "wallet_address": wallet_address,
            "token": token,
            "symbol": symbol or token[:6],
            "signature": signature,
            "wallet_buy_time": _stamp(wallet_time),
            "wallet_price": float(wallet_price),
            "our_buy_time": _stamp(observed_time),
            "our_price": our_price,
            "observed_price": float(observed_price),
            "latency_seconds": round(latency_seconds(wallet_time, observed_time), 3),
            "entry_slippage_pct": round(slippage_pct(wallet_price, our_price), 4),
            "amount": coins,
            "opened_at": observed_time,
        }
        self.positions[key] = row
        self._log_fill(row, "open", our_price, None, observed_time)
        return row

    def close_copy(
        self,
        *,
        wallet_address: str,
        token: str,
        observed_price: float,
        observed_time: datetime,
        reason: str,
        wallet_exit_price: float | None = None,
    ) -> dict[str, Any] | None:
        key = self._key(wallet_address, token)
        row = self.positions.get(key)
        if row is None or observed_price <= 0:
            return None
        our_exit = fill_price(observed_price, "sell")
        wallet_exit = float(wallet_exit_price if wallet_exit_price is not None else observed_price)
        our_return = return_pct(row["our_price"], our_exit)
        wallet_return = return_pct(row["wallet_price"], wallet_exit)
        our_pnl = COPY_TEST_SIZE_USD * our_return / 100.0
        wallet_pnl = COPY_TEST_SIZE_USD * wallet_return / 100.0
        self.capital += COPY_TEST_SIZE_USD + our_pnl
        closed = {
            **{k: v for k, v in row.items() if k != "opened_at"},
            "our_exit_time": _stamp(observed_time),
            "our_exit_price": our_exit,
            "wallet_exit_price": wallet_exit,
            "wallet_return_pct": round(wallet_return, 4),
            "our_return_pct": round(our_return, 4),
            "our_pnl_usd": round(our_pnl, 4),
            "wallet_pnl_usd": round(wallet_pnl, 4),
            "exit_reason": reason,
        }
        self.positions.pop(key, None)
        self.trades.append(closed)
        self.trades = self.trades[-200:]
        self._log_fill(row, "close", our_exit, our_pnl, observed_time)
        return closed

    def mark(self, wallet_address: str, token: str, price: float, now: datetime) -> dict[str, Any] | None:
        """Stop at -50% or after 24 hours. A wallet sell is handled separately."""
        key = self._key(wallet_address, token)
        row = self.positions.get(key)
        if row is None or price <= 0:
            return None
        if price <= row["our_price"] * (1.0 - COPY_TEST_STOP):
            return self.close_copy(
                wallet_address=wallet_address,
                token=token,
                observed_price=price,
                observed_time=now,
                reason="stop",
                wallet_exit_price=price,
            )
        opened = row["opened_at"]
        if now - opened >= COPY_TEST_HOLD:
            return self.close_copy(
                wallet_address=wallet_address,
                token=token,
                observed_price=price,
                observed_time=now,
                reason="time",
                wallet_exit_price=price,
            )
        return None

    def summary(self) -> list[dict[str, Any]]:
        rows = []
        for wallet in COPY_TEST_WALLETS:
            done = [trade for trade in self.trades if trade["wallet"] == wallet["name"]]
            wins = [trade for trade in done if trade["our_pnl_usd"] > 0]
            rows.append(
                {
                    "wallet": wallet["name"],
                    "address": wallet["address"],
                    "trades": len(done),
                    "wins": len(wins),
                    "win_rate_pct": None if not done else round(100.0 * len(wins) / len(done), 1),
                    "median_latency_seconds": median([trade["latency_seconds"] for trade in done]),
                    "our_net_pnl_usd": round(sum(trade["our_pnl_usd"] for trade in done), 4),
                    "wallet_net_pnl_usd": round(sum(trade["wallet_pnl_usd"] for trade in done), 4),
                }
            )
        return rows

    def status(self, feed: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "enabled": True,
            "live_copy": False,
            "capital": round(self.capital, 2),
            "size_usd": COPY_TEST_SIZE_USD,
            "max_open": COPY_TEST_MAX_OPEN,
            "open_positions": len(self.positions),
            "wallets": self.summary(),
            "feed": feed or {"mode": "starting", "connected": False},
        }

    def public_state(self, feed: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "summary": self.summary(),
            "trades": list(reversed(self.trades)),
            "open_positions": [
                {key: value for key, value in row.items() if key != "opened_at"}
                for row in self.positions.values()
            ],
            "skipped": list(self.skipped[-20:]),
            "feed": feed or {"mode": "starting", "connected": False},
            "limits": (
                "Public Solana RPC often refuses or slows logsSubscribe and "
                "getTransaction. The feed falls back to a 60 second poll and retries "
                "the socket. A Helius key in HELIUS_API_KEY is optional and is never stored."
            ),
        }

    def _skip(self, symbol: str, reason: str) -> None:
        self.skipped.append({"symbol": symbol, "reason": reason})
        self.skipped = self.skipped[-20:]

    def _log_fill(self, row: dict[str, Any], action: str, price: float, pnl: float | None, moment: datetime) -> None:
        getter = self.store_getter
        store = getter() if getter is not None else None
        if store is None:
            return
        stamp = _stamp(moment)
        store.append_trade_events(
            [
                {
                    "event_key": f"copy_test|{row['wallet_address']}|{row['token']}|{action}|{row.get('signature') or stamp}",
                    "recorded_at": stamp,
                    "bot": "copy_test",
                    "symbol": row["symbol"],
                    "side": "long",
                    "action": action,
                    "amount": round(float(row["amount"]), 8),
                    "price": round(float(price), 8),
                    "notional_usd": COPY_TEST_SIZE_USD,
                    "realized_pnl": None if pnl is None else round(float(pnl), 4),
                    "reason": "copy_test",
                    "backfilled": False,
                }
            ]
        )
