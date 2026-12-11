"""Paper sniper decisions. Every buy, including copies, goes through the filters."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from core.meme_price_fix import MAX_MARK_JUMP, jump_is_impossible
from meme_sniper.core.executor import Executor
from meme_sniper.core.filters import TokenFilter, TokenInfo
from meme_sniper.core.risk import ClosedTrade, Position, SniperRiskManager
from meme_sniper.core.wallet_copy import CopySignal, WalletCopyManager

logger = logging.getLogger(__name__)


def assert_paper_only(sniper: "MemeSniper") -> None:
    if sniper.executor.mode != "paper":
        raise RuntimeError("Meme sniper refused to start because it was not in paper mode")


class MemeSniper:
    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.leverage = 1.0
        if float(config.get("leverage", 1) or 1) != 1:
            logger.warning("Meme sniper ignored a leverage setting. Memes are never leveraged.")
        requested = str(config.get("mode", "paper")).lower()
        if requested != "paper":
            logger.warning("Config asked for %s mode. Forcing paper mode.", requested)
        capital_cfg = config.get("capital", {}) or {}
        risk_cfg = config.get("risk", {}) or {}

        self.risk = SniperRiskManager(
            initial_capital=float(capital_cfg.get("initial", 100)),
            max_position_usd=float(capital_cfg.get("max_position_usd", 10)),
            max_open_positions=int(capital_cfg.get("max_open_positions", 3)),
            daily_loss_limit=float(capital_cfg.get("daily_loss_limit_usd", 20)),
            take_profit_1=float(risk_cfg.get("take_profit_1", 1.0)),
            take_profit_2=float(risk_cfg.get("take_profit_2", 3.0)),
            take_profit_3=float(risk_cfg.get("take_profit_3", 7.0)),
            stop_loss=float(risk_cfg.get("stop_loss", 0.25)),
        )
        self.filters = TokenFilter(config)
        self.executor = Executor(mode="paper")
        execution = config.get("execution") or {}
        self.executor.cost_rate = float(execution.get("fee_rate", 0.0)) + float(execution.get("slippage_rate", 0.0))
        self.executor.delay_seconds = float(execution.get("delay_seconds", 0.0))
        self.wallet_copy = WalletCopyManager(risk_manager=self.risk)
        self.time_stop_minutes = float(risk_cfg.get("time_stop_minutes", 0))
        fraction = float(risk_cfg.get("take_profit_size", risk_cfg.get("take_profit_1_size", 1 / 3)))
        self.tp1_fraction = min(0.9, max(0.1, fraction))
        self.trail_pct = float(risk_cfg.get("trail_pct", 0.20))
        self.rejections: list[dict[str, str]] = []
        scanner_cfg = config.get("scanner") or {}
        self.scanner_max_usd = float(scanner_cfg.get("max_position_usd", 25))
        self.scanner_max_positions = int(scanner_cfg.get("max_open_positions", 5))
        self.scanner_reentry_hours = float(scanner_cfg.get("reentry_hours", 24))
        self.scanner_cost_rate = float(scanner_cfg.get("cost_rate", 0.02))
        self.scanner_tp_multiple = float(scanner_cfg.get("take_profit_multiple", 2))
        self.scanner_second_multiple = float(scanner_cfg.get("second_target_multiple", 3))
        self.scanner_tp_fraction = float(scanner_cfg.get("take_profit_fraction", 0.5))
        self.scanner_stop_pct = float(scanner_cfg.get("stop_loss_pct", 0.30))
        self.scanner_time_stop_hours = float(scanner_cfg.get("time_stop_hours", 72))
        self.scanner_recent: dict[str, datetime] = {}

    def evaluate_token(self, token: TokenInfo) -> tuple[bool, str]:
        can_open, reason = self.risk.can_open()
        if not can_open:
            return False, reason
        return self.filters.is_valid(token)

    def open_trade(self, token: TokenInfo, source: str = "filter") -> Position | None:
        key = self._key(token)
        if key in self.risk.positions:
            logger.info("Skipped %s (%s): already in a paper position", token.symbol, source)
            return None
        ok, reason = self.evaluate_token(token)
        if not ok:
            self.note_rejection(token.symbol, reason)
            logger.info("Skipped %s (%s): %s", token.symbol, source, reason)
            return None
        return self._buy(token, key, self.risk.position_size(), source)

    def handle_copy_signal(self, signal: CopySignal, token: TokenInfo) -> Position | None:
        """Paper-copy a wallet buy only after the same safety filters as a normal snipe."""
        wallet = self.wallet_copy.wallets.get(signal.wallet_address)
        if wallet is None or not wallet.copy_allowed:
            logger.info("Ignored copy from %s because that wallet is not cleared to copy", signal.wallet_name)
            return None
        if not token.symbol:
            token.symbol = signal.token_symbol
        if not token.address:
            token.address = signal.token_address
        if token.price <= 0:
            token.price = signal.entry_price
        key = self._key(token)
        if key in self.risk.positions:
            logger.info("Skipped copy %s: already in a paper position", token.symbol)
            return None
        ok, reason = self.evaluate_token(token)
        if not ok:
            self.note_rejection(token.symbol, reason)
            logger.info("Skipped copy %s from %s: %s", token.symbol, signal.wallet_name, reason)
            return None
        usd_size = min(float(signal.amount_usd), self.risk.position_size())
        return self._buy(token, key, usd_size, f"copy:{signal.wallet_name}")

    def check_position(
        self,
        key: str,
        current_price: float,
        now: datetime | None = None,
    ) -> str | None:
        pos = self.risk.positions.get(key)
        if not pos:
            return None
        if not self._accept_mark(pos, current_price):
            return None
        moment = now or datetime.now(timezone.utc)
        if str(pos.source).startswith("scanner"):
            return self._check_scanner_exit(key, pos, current_price, moment)
        age_minutes = (moment - pos.entry_time).total_seconds() / 60.0
        if pos.tp1_done:
            pos.peak_price = max(pos.peak_price or current_price, current_price)
            trailed = pos.peak_price * (1.0 - self.trail_pct)
            pos.stop_loss = max(pos.entry_price, trailed)
        if self.time_stop_minutes > 0 and age_minutes >= self.time_stop_minutes:
            self._exit_all(key, current_price, "time", moment)
            return "time"
        signals = self.risk.check_exits(key, current_price)
        if "sl" in signals:
            self._exit_all(key, current_price, "sl", moment)
            return "sl"
        if "tp1" not in signals:
            return None
        original = pos.original_amount or pos.amount
        sell_amount = min(original * self.tp1_fraction, pos.amount)
        order = self.executor.sell(pos.symbol, sell_amount, current_price)
        if order["status"] != "filled":
            return None
        pos.tp1_done = True
        pos.peak_price = current_price
        pos.stop_loss = pos.entry_price
        self.risk.reduce_position(key, sell_amount, order["price"], "tp1", now=moment)
        logger.info("TP1 hit on %s – sold one third and moved the stop to breakeven", pos.symbol)
        return "tp1"

    def scanner_size_usd(self) -> float:
        """At most $25, and never more than the paper cash that is left."""
        return max(0.0, min(self.scanner_max_usd, self.risk.capital))

    def scanner_block_reason(self, token: TokenInfo, now: datetime | None = None) -> str | None:
        moment = now or datetime.now(timezone.utc)
        self.risk.roll_day(moment)
        if self.risk.halted:
            return self.risk.halt_reason or "Halted"
        if self.risk.daily_pnl <= -self.risk.daily_loss_limit:
            return "Daily loss limit hit"
        if len(self.risk.positions) >= self.scanner_max_positions:
            return "Max open positions reached"
        if self.scanner_size_usd() < 1:
            return "Not enough paper capital left"
        last = self.scanner_recent.get(token.address or token.symbol)
        if last is not None and (moment - last).total_seconds() < self.scanner_reentry_hours * 3600:
            return "Already traded this coin in the last 24h"
        if self._key(token) in self.risk.positions:
            return "Already in a paper position"
        return None

    def open_scanner_trade(self, token: TokenInfo, now: datetime | None = None) -> Position | None:
        """Paper buy after the scanner filters. Leverage stays off."""
        reason = self.scanner_block_reason(token, now=now)
        if reason:
            self.note_rejection(token.symbol, reason)
            return None
        saved = self.executor.cost_rate
        self.executor.cost_rate = self.scanner_cost_rate
        try:
            position = self._buy(token, self._key(token), self.scanner_size_usd(), "scanner")
        finally:
            self.executor.cost_rate = saved
        if position is not None:
            self._remember_scan(token.address or token.symbol, now or datetime.now(timezone.utc))
            position.stop_loss = position.entry_price * (1.0 - self.scanner_stop_pct)
        return position

    def _check_scanner_exit(self, key: str, pos: Position, price: float, moment: datetime) -> str | None:
        if price <= pos.entry_price * (1.0 - self.scanner_stop_pct):
            self._scanner_exit_all(key, price, "stop", moment)
            return "stop"
        age_hours = (moment - pos.entry_time).total_seconds() / 3600.0
        if self.scanner_time_stop_hours > 0 and age_hours >= self.scanner_time_stop_hours:
            self._scanner_exit_all(key, price, "time", moment)
            return "time"
        if not pos.tp1_done and price >= pos.entry_price * self.scanner_tp_multiple:
            sold = self._scanner_reduce(key, pos, price, self.scanner_tp_fraction, "2x", moment)
            if sold:
                pos.tp1_done = True
                return "2x"
            return None
        if pos.tp1_done and price >= pos.entry_price * self.scanner_second_multiple:
            self._scanner_exit_all(key, price, "3x", moment)
            return "3x"
        return None

    def _scanner_reduce(
        self,
        key: str,
        pos: Position,
        price: float,
        fraction: float,
        reason: str,
        moment: datetime,
    ) -> bool:
        original = pos.original_amount or pos.amount
        sell_amount = min(original * fraction, pos.amount)
        if sell_amount <= 0:
            return False
        saved = self.executor.cost_rate
        self.executor.cost_rate = self.scanner_cost_rate
        try:
            order = self.executor.sell(pos.symbol, sell_amount, price)
        finally:
            self.executor.cost_rate = saved
        if order["status"] != "filled":
            return False
        self.risk.reduce_position(key, sell_amount, order["price"], reason, now=moment)
        return True

    def _scanner_exit_all(self, key: str, price: float, reason: str, moment: datetime) -> None:
        saved = self.executor.cost_rate
        self.executor.cost_rate = self.scanner_cost_rate
        try:
            self._exit_all(key, price, reason, moment)
        finally:
            self.executor.cost_rate = saved
        self._remember_scan(key, moment)

    def _remember_scan(self, key: str, moment: datetime) -> None:
        self.scanner_recent[key] = moment
        if len(self.scanner_recent) > 300:
            from core.bounds import trim_oldest

            trim_oldest(self.scanner_recent, 300, lambda item: self.scanner_recent[item])

    def note_rejection(self, symbol: str, reason: str) -> None:
        self.rejections.append(
            {
                "symbol": symbol,
                "reason": reason,
                "at": datetime.now(timezone.utc).strftime("%H:%M:%S"),
            }
        )
        self.rejections = self.rejections[-20:]

    def dashboard_positions(self) -> list[dict]:
        rows = []
        for pos in list(self.risk.positions.values()):
            rows.append(
                {
                    "bot": "meme_sniper",
                    "symbol": pos.symbol,
                    "side": "long",
                    "amount": pos.amount,
                    "entry_price": pos.entry_price,
                }
            )
        return rows

    def dashboard_trades(self, limit: int = 15) -> list[dict]:
        return [trade.as_dashboard() for trade in self.risk.get_closed_trades(limit)]

    def _buy(self, token: TokenInfo, key: str, usd_size: float, source: str) -> Position | None:
        if usd_size < 1:
            logger.info("Skipped %s (%s): paper size below $1", token.symbol, source)
            return None
        order = self.executor.buy(token.symbol, usd_size, token.price)
        if order["status"] != "filled":
            logger.warning("Paper buy rejected for %s: %s", token.symbol, order.get("reason"))
            return None
        pos = self.risk.open_position(
            key=key,
            symbol=token.symbol,
            amount=order["amount"],
            entry_price=order["price"],
            token_address=token.address,
            pair_address=token.pair_address,
            source=source,
        )
        if pos is None:
            logger.warning("Paper buy for %s was not recorded", token.symbol)
            return None
        logger.info("Opened paper position via %s: %s | size $%.2f", source, token.symbol, usd_size)
        return pos

    def _exit_all(self, key: str, price: float, reason: str, now: datetime) -> ClosedTrade | None:
        pos = self.risk.positions.get(key)
        if not pos:
            return None
        order = self.executor.sell(pos.symbol, pos.amount, price)
        if order["status"] != "filled":
            return None
        trade = self.risk.reduce_position(key, pos.amount, order["price"], reason, now=now)
        if trade is not None:
            logger.info("%s on %s | PnL: $%.2f", reason.upper(), pos.symbol, trade.pnl)
        return trade

    @staticmethod
    def _accept_mark(pos: Position, price: float) -> bool:
        """Ignore a mark that jumped more than 20x since the previous one.

        A real meme can double. It does not go from five cents to twenty-four
        dollars between two polls. That quote is not a fill.
        """
        previous = pos.last_mark if pos.last_mark and pos.last_mark > 0 else pos.entry_price
        if jump_is_impossible(previous, price, MAX_MARK_JUMP):
            logger.warning(
                "Rejected %s price %.8f. It moved more than %.0fx from the last mark %.8f, so this tick is ignored.",
                pos.symbol,
                float(price or 0),
                MAX_MARK_JUMP,
                float(previous or 0),
            )
            return False
        pos.last_mark = float(price)
        return True

    @staticmethod
    def _key(token: TokenInfo) -> str:
        if token.address and len(token.address) > 20:
            return token.address
        return token.symbol
