"""Paper-only swing bot. It buys dips inside an uptrend and never sends a live order."""

from __future__ import annotations

import asyncio
import logging

from backtest.data import ensure_cache, frame_from_rows
from backtest.swing import SwingParams, simulate_swing_portfolio
from bots.ensemble_trend_bot import _btc_above_average
from core.daily_schedule import dates_to_catch_up, slice_frames
from core.positions import blend_entry, book_equity, coin_position, entry_from_orders
from core.trade_log import events_for_weight_change, fill_reason, later_resize_date, reconcile_size_event
from core.portfolio_guard import PortfolioGuard

logger = logging.getLogger(__name__)

FORWARD_TEST_LABEL = "Paper forward test – did not pass all backtest criteria"


class SwingBot:
    def __init__(self, config, allocated_equity: float, trading_mode: str = "paper") -> None:
        self.config = config
        self.name = config.name
        self.allocated_equity = float(allocated_equity)
        self.equity = float(allocated_equity)
        self.trading_mode = "paper"
        if str(trading_mode).lower() != "paper":
            logger.warning("Swing bot refused live mode (%s). Staying on paper.", trading_mode)
        self.running = False
        self.guard: PortfolioGuard | None = None
        self.weights: dict[str, float] = {}
        self.last_prices: dict[str, float] = {}
        self.entry_prices: dict[str, float] = {}
        self.paper_orders: list[dict] = []
        self._log_events: list[dict] = []
        self.last_decision_date: str | None = None
        self.store = None
        self.status_note = FORWARD_TEST_LABEL
        self._task: asyncio.Task | None = None

    @classmethod
    def from_config(cls, config, exchange, risk_manager, metrics, telegram, allocated_equity, trading_mode="paper"):
        del exchange, risk_manager, metrics, telegram
        return cls(config, allocated_equity, trading_mode)

    def attach_store(self, store) -> None:
        self.store = store
        saved = store.load_bot(self.name) if store else None
        if not saved:
            return
        self.last_decision_date = saved.get("last_decision_date")
        self.weights = dict(saved.get("weights") or {})
        self.last_prices = dict(saved.get("prices") or {})
        self.entry_prices = {key: float(value) for key, value in (saved.get("entry_prices") or {}).items()}
        self.paper_orders = list(saved.get("orders") or [])
        if saved.get("equity") is not None:
            self.equity = float(saved["equity"])
        self._fill_missing_entries()
        self._persist()

    def attach_guard(self, guard: PortfolioGuard) -> None:
        self.guard = guard
        guard.update_bot(self.name, self.equity)

    async def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while self.running:
            try:
                await asyncio.to_thread(self._rebalance)
            except Exception as exc:
                self.status_note = f"Daily check failed: {exc}"
                logger.warning("swing_rebalance_failed %s", exc)
            try:
                await asyncio.sleep(60 * 60)
            except asyncio.CancelledError:
                raise

    def run_daily_decision(self, coins: dict, decision_date: str) -> list[dict]:
        """Place paper buys and sells for one daily bar. The same date does nothing twice."""
        if not decision_date or decision_date == self.last_decision_date:
            return []
        params = self._params()
        regime = _btc_above_average(coins["BTCUSDT"]) if "BTCUSDT" in coins else None
        result = simulate_swing_portfolio(coins, params, initial_equity=max(self.equity, 1.0), regime=regime)
        scale = self.guard.exposure_scale(self.name) if self.guard else 1.0
        targets = {symbol: weight * scale for symbol, weight in result.ending_weights.items()}
        orders = []
        for symbol, new_weight in targets.items():
            old_weight = self.weights.get(symbol, 0.0)
            frame = coins.get(symbol) or {}
            closes = frame.get("close") or []
            price = closes[-1] if closes else self.last_prices.get(symbol)
            if not price or price <= 0:
                continue
            if abs(new_weight - old_weight) < 1e-4:
                self.last_prices[symbol] = price
                continue
            side = "buy" if new_weight > old_weight else "sell"
            usd = abs(new_weight - old_weight) * self.equity
            fill = price * (1.0 + params.cost if side == "buy" else 1.0 - params.cost)
            orders.append(
                {
                    "symbol": symbol,
                    "side": side,
                    "usd": round(usd, 2),
                    "price": fill,
                    "signal_price": price,
                    "mode": "paper",
                    "date": decision_date,
                }
            )
            self.last_prices[symbol] = price
            previous_entry = self.entry_prices.get(symbol)
            scale = self.guard.exposure_scale(self.name) if self.guard else 1.0
            stopped = bool(self.guard and self.name in self.guard.paused_bots)
            self._log_events.extend(
                events_for_weight_change(
                    bot=self.name,
                    symbol=symbol,
                    old_weight=old_weight,
                    new_weight=new_weight,
                    equity=book_equity(self.allocated_equity, self.equity),
                    price=fill,
                    entry_price=previous_entry,
                    reason=fill_reason(old_weight, new_weight, scale, stopped),
                    decision_date=decision_date,
                )
            )
            entry = blend_entry(self.entry_prices.get(symbol), old_weight, new_weight, fill)
            if entry is None:
                self.entry_prices.pop(symbol, None)
            else:
                self.entry_prices[symbol] = entry
        self._flush_log()
        self.weights = targets
        self.last_decision_date = decision_date
        self.paper_orders.extend(orders)
        self.paper_orders = self.paper_orders[-400:]
        if self.guard is not None:
            self.guard.update_bot(self.name, self.equity)
        blocked = regime is not None and not regime.get(decision_date, False)
        if blocked and not any(weight > 0 for weight in targets.values()):
            self.status_note = FORWARD_TEST_LABEL + ". Bitcoin is under its 200-day average, so this bot stays in cash."
        elif orders:
            self.status_note = f"{FORWARD_TEST_LABEL}. Last daily paper fills: {len(orders)}."
        else:
            self.status_note = FORWARD_TEST_LABEL + ". No weight change today."
        logger.info("swing_paper_orders %s", orders)
        self._persist()
        return orders

    def catch_up(self, coins: dict) -> list[dict]:
        dates = [date for frame in coins.values() for date in (frame.get("date") or [])]
        orders = []
        for day in dates_to_catch_up(dates, self.last_decision_date):
            orders.extend(self.run_daily_decision(slice_frames(coins, day), day))
        return orders

    def _persist(self) -> None:
        store = self.store
        if store is None:
            return
        store.save_bot(
            self.name,
            {
                "last_decision_date": self.last_decision_date,
                "weights": self.weights,
                "prices": self.last_prices,
                "entry_prices": self.entry_prices,
                "orders": self.paper_orders,
                "equity": self.equity,
                "status_note": self.status_note,
            },
        )
        store.save_orders(self.name, self.paper_orders)
        self._flush_log()
        store.replace_positions(self.name, self._position_rows())
        self._reconcile_saved_size()
        store.record_equity(self.name, self.equity)

    def _reconcile_saved_size(self) -> None:
        """The allocation can change the coin count without a new order. Log that gap once."""
        if self.store is None:
            return
        logged = self.store.trade_events()
        extra = []
        for row in self._position_rows():
            item = dict(row)
            item["bot"] = self.name
            item["resized_at"] = later_resize_date(self.paper_orders, row["symbol"], logged, self.name, row["side"])
            event = reconcile_size_event(item, logged)
            if event:
                extra.append(event)
                logged.append(event)
        self.store.append_trade_events(extra)

    def _flush_log(self) -> None:
        if self.store is not None and self._log_events:
            self.store.append_trade_events(self._log_events)
        self._log_events = []

    def _fill_missing_entries(self) -> None:
        for symbol in list(self.weights):
            if self.entry_prices.get(symbol):
                continue
            entry = entry_from_orders(self.paper_orders, symbol)
            if entry:
                self.entry_prices[symbol] = entry

    def _position_rows(self) -> list[dict]:
        rows = []
        for symbol, weight in self.weights.items():
            if abs(weight) <= 1e-9:
                continue
            price = self.entry_prices.get(symbol) or self.last_prices.get(symbol) or 0
            sized = coin_position(weight, book_equity(self.allocated_equity, self.equity), price) if price else {"amount": abs(weight)}
            rows.append({
                "symbol": symbol,
                "side": "long" if weight > 0 else "short",
                "amount": abs(sized["amount"]),
                "entry_price": self.entry_prices.get(symbol) or self.last_prices.get(symbol),
            })
        return rows

    def _rebalance(self) -> None:
        symbols = {
            "BTCUSDT": "2017-08-17",
            "ETHUSDT": "2017-08-17",
            "SOLUSDT": "2020-08-11",
            "HYPEUSDT": "2024-01-01",
        }
        data = ensure_cache(symbols, catch_up=True)
        coins = {symbol: frame_from_rows(rows) for symbol, rows in data.items() if rows}
        self.catch_up(coins)

    def _params(self) -> SwingParams:
        raw = self.config.parameters
        return SwingParams(
            sma_trend=int(raw.get("sma_trend", 100)),
            rsi_length=int(raw.get("rsi_length", 2)),
            rsi_entry=float(raw.get("rsi_entry", 10)),
            rsi_exit=float(raw.get("rsi_exit", 70)),
            atr_length=int(raw.get("atr_length", 14)),
            atr_mult=float(raw.get("atr_mult", 2)),
            max_hold=int(raw.get("max_hold", 12)),
            target_vol=float(raw.get("target_vol", 0.15)),
            vol_lookback=int(raw.get("vol_lookback", 90)),
            fee=float(raw.get("fee_rate", 0.001)),
            slippage=float(raw.get("slippage_rate", 0.001)),
            per_coin_cap=float(raw.get("per_coin_cap", 0.25)),
            gross_cap=float(raw.get("gross_cap", 0.60)),
        )
