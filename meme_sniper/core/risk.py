"""Position and loss limits for the paper meme sniper."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class Position:
    key: str
    symbol: str
    amount: float
    entry_price: float
    entry_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    take_profit_1: float | None = None
    take_profit_2: float | None = None
    stop_loss: float | None = None
    token_address: str = ""
    pair_address: str = ""
    source: str = ""
    original_amount: float = 0.0
    peak_price: float = 0.0
    last_mark: float = 0.0
    take_profit_3: float | None = None
    tp1_done: bool = False
    tp2_done: bool = False
    tp3_done: bool = False


@dataclass
class ClosedTrade:
    symbol: str
    amount: float
    entry_price: float
    exit_price: float
    pnl: float
    reason: str
    opened_at: datetime
    closed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    source: str = ""
    token_address: str = ""
    pair_address: str = ""

    def as_dashboard(self) -> dict:
        return {
            "bot": "meme_sniper",
            "symbol": self.symbol,
            "side": "long",
            "amount": self.amount,
            "entry_price": self.entry_price,
            "exit_price": self.exit_price,
            "pnl": self.pnl,
            "opened_at": self.opened_at.isoformat(),
            "closed_at": self.closed_at.isoformat(),
        }


class SniperRiskManager:
    def __init__(
        self,
        initial_capital: float = 100.0,
        max_position_usd: float = 10.0,
        max_open_positions: int = 3,
        daily_loss_limit: float = 20.0,
        take_profit_1: float = 1.0,
        take_profit_2: float = 3.0,
        take_profit_3: float = 7.0,
        stop_loss: float = 0.25,
    ):
        self.initial_capital = initial_capital
        self.capital = initial_capital
        self.max_position_usd = max_position_usd
        self.max_open_positions = max_open_positions
        self.daily_loss_limit = daily_loss_limit
        self.take_profit_1 = take_profit_1
        self.take_profit_2 = take_profit_2
        self.take_profit_3 = take_profit_3
        self.stop_loss = stop_loss
        self.positions: dict[str, Position] = {}
        self.closed_trades: list[ClosedTrade] = []
        self.daily_pnl = 0.0
        self.daily_reset = datetime.now(timezone.utc).date()
        self.halted = False
        self.halt_reason: str | None = None

    def snapshot(self) -> dict:
        def stamp(value: datetime) -> str:
            return value.isoformat()

        return {
            "capital": self.capital,
            "daily_pnl": self.daily_pnl,
            "daily_reset": self.daily_reset.isoformat(),
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "positions": [
                {
                    "key": pos.key,
                    "symbol": pos.symbol,
                    "amount": pos.amount,
                    "entry_price": pos.entry_price,
                    "entry_time": stamp(pos.entry_time),
                    "take_profit_1": pos.take_profit_1,
                    "take_profit_2": pos.take_profit_2,
                    "take_profit_3": pos.take_profit_3,
                    "stop_loss": pos.stop_loss,
                    "token_address": pos.token_address,
                    "pair_address": pos.pair_address,
                    "source": pos.source,
                    "original_amount": pos.original_amount,
                    "peak_price": pos.peak_price,
                    "last_mark": pos.last_mark,
                    "tp1_done": pos.tp1_done,
                    "tp2_done": pos.tp2_done,
                    "tp3_done": pos.tp3_done,
                }
                for pos in self.positions.values()
            ],
            "closed_trades": [
                {
                    "symbol": trade.symbol,
                    "amount": trade.amount,
                    "entry_price": trade.entry_price,
                    "exit_price": trade.exit_price,
                    "pnl": trade.pnl,
                    "reason": trade.reason,
                    "opened_at": stamp(trade.opened_at),
                    "closed_at": stamp(trade.closed_at),
                    "source": trade.source,
                    "token_address": trade.token_address,
                    "pair_address": trade.pair_address,
                }
                for trade in self.closed_trades
            ],
        }

    def restore(self, data: dict | None) -> None:
        if not data:
            return
        self.capital = float(data.get("capital", self.capital))
        self.daily_pnl = float(data.get("daily_pnl", 0))
        reset = data.get("daily_reset")
        if reset:
            self.daily_reset = datetime.fromisoformat(str(reset)).date()
        self.halted = bool(data.get("halted", False))
        self.halt_reason = data.get("halt_reason")
        self.positions = {}
        for raw in data.get("positions") or []:
            pos = Position(
                key=raw["key"],
                symbol=raw["symbol"],
                amount=float(raw["amount"]),
                entry_price=float(raw["entry_price"]),
                entry_time=datetime.fromisoformat(raw["entry_time"]),
                take_profit_1=raw.get("take_profit_1"),
                take_profit_2=raw.get("take_profit_2"),
                take_profit_3=raw.get("take_profit_3"),
                stop_loss=raw.get("stop_loss"),
                token_address=raw.get("token_address") or "",
                pair_address=raw.get("pair_address") or "",
                source=raw.get("source") or "",
                original_amount=float(raw.get("original_amount") or raw["amount"]),
                peak_price=float(raw.get("peak_price") or 0),
                last_mark=float(raw.get("last_mark") or 0),
                tp1_done=bool(raw.get("tp1_done")),
                tp2_done=bool(raw.get("tp2_done")),
                tp3_done=bool(raw.get("tp3_done")),
            )
            self.positions[pos.key] = pos
        self.closed_trades = [
            ClosedTrade(
                symbol=raw["symbol"],
                amount=float(raw["amount"]),
                entry_price=float(raw["entry_price"]),
                exit_price=float(raw["exit_price"]),
                pnl=float(raw["pnl"]),
                reason=raw.get("reason") or "",
                opened_at=datetime.fromisoformat(raw["opened_at"]),
                closed_at=datetime.fromisoformat(raw["closed_at"]),
                source=raw.get("source") or "",
                token_address=raw.get("token_address") or "",
                pair_address=raw.get("pair_address") or "",
            )
            for raw in data.get("closed_trades") or []
        ]

    def roll_day(self, now: datetime | None = None) -> None:
        today = (now or datetime.now(timezone.utc)).date()
        if today == self.daily_reset:
            return
        self.daily_pnl = 0.0
        self.daily_reset = today
        if self.halted and (self.halt_reason or "").startswith("Daily loss"):
            self.halted = False
            self.halt_reason = None

    def can_open(self) -> tuple[bool, str]:
        self.roll_day()
        if self.halted:
            return False, self.halt_reason or "Halted"
        if len(self.positions) >= self.max_open_positions:
            return False, "Max open positions reached"
        if self.daily_pnl <= -self.daily_loss_limit:
            self.halted = True
            self.halt_reason = f"Daily loss limit hit: {self.daily_pnl:.2f}"
            return False, self.halt_reason
        if self.capital < 1:
            return False, "Not enough paper capital left"
        return True, "OK"

    def position_size(self) -> float:
        """USD size for the next paper buy."""
        sized = min(self.max_position_usd, self.capital * 0.12, self.capital)
        return max(0.0, sized)

    def open_position(
        self,
        key: str,
        symbol: str,
        amount: float,
        entry_price: float,
        token_address: str = "",
        pair_address: str = "",
        source: str = "",
    ) -> Position | None:
        if key in self.positions or amount <= 0 or entry_price <= 0:
            return None
        cost = amount * entry_price
        if cost > self.capital + 1e-9:
            return None
        self.capital -= cost
        pos = Position(
            key=key,
            symbol=symbol,
            amount=amount,
            entry_price=entry_price,
            take_profit_1=entry_price * (1 + self.take_profit_1) if self.take_profit_1 > 0 else None,
            take_profit_2=entry_price * (1 + self.take_profit_2) if self.take_profit_2 > 0 else None,
            take_profit_3=entry_price * (1 + self.take_profit_3) if self.take_profit_3 > 0 else None,
            stop_loss=entry_price * (1 - self.stop_loss),
            token_address=token_address,
            pair_address=pair_address,
            source=source,
            original_amount=amount,
            last_mark=entry_price,
        )
        self.positions[key] = pos
        return pos

    def reduce_position(
        self,
        key: str,
        sell_amount: float,
        exit_price: float,
        reason: str,
        now: datetime | None = None,
    ) -> ClosedTrade | None:
        pos = self.positions.get(key)
        if not pos or sell_amount <= 0 or exit_price < 0:
            return None
        sell_amount = min(sell_amount, pos.amount)
        pnl = (exit_price - pos.entry_price) * sell_amount
        self.capital += sell_amount * exit_price
        self.daily_pnl += pnl
        pos.amount -= sell_amount
        trade = ClosedTrade(
            symbol=pos.symbol,
            amount=sell_amount,
            entry_price=pos.entry_price,
            exit_price=exit_price,
            pnl=pnl,
            reason=reason,
            opened_at=pos.entry_time,
            closed_at=now or datetime.now(timezone.utc),
            source=pos.source,
            token_address=pos.token_address,
            pair_address=pos.pair_address,
        )
        self.closed_trades.append(trade)
        if len(self.closed_trades) > 200:
            self.closed_trades = self.closed_trades[-200:]
        if pos.amount <= 1e-9:
            self.positions.pop(key, None)
        self._check_daily_loss()
        return trade

    def _check_daily_loss(self) -> None:
        if self.daily_pnl <= -self.daily_loss_limit:
            self.halted = True
            self.halt_reason = f"Daily loss limit hit: {self.daily_pnl:.2f}"

    def check_exits(self, key: str, current_price: float) -> list[str]:
        """Levels crossed now. A stop replaces the profit ladder."""
        pos = self.positions.get(key)
        if not pos or current_price <= 0:
            return []
        if pos.stop_loss is not None and current_price <= pos.stop_loss:
            return ["sl"]
        hits = []
        if pos.take_profit_3 is not None and not pos.tp3_done and current_price >= pos.take_profit_3:
            hits.append("tp3")
        if pos.take_profit_2 is not None and not pos.tp2_done and current_price >= pos.take_profit_2:
            hits.append("tp2")
        if pos.take_profit_1 is not None and not pos.tp1_done and current_price >= pos.take_profit_1:
            hits.append("tp1")
        return hits

    def get_closed_trades(self, limit: int = 15) -> list[ClosedTrade]:
        return list(reversed(self.closed_trades[-limit:]))
