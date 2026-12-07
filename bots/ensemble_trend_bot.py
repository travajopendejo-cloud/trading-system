"""Paper-only daily Donchian ensemble. It never sends a live order."""

from __future__ import annotations

import asyncio
import logging

from backtest.data import ensure_cache, frame_from_rows
from backtest.ensemble import MAX_GROSS_LEVERAGE, EnsembleParams, simulate_portfolio
from core.daily_schedule import dates_to_catch_up, slice_frames
from core.positions import blend_entry, book_equity, coin_position, entry_from_orders
from core.trade_log import events_for_weight_change, fill_reason, later_resize_date, reconcile_size_event
from core.portfolio_guard import PortfolioGuard

logger = logging.getLogger(__name__)

FORWARD_TEST = "Paper forward test - did not pass all backtest criteria yet."


def short_label(scale: float) -> str:
    """One sentence for the dashboard. Half size is the book that fit under a 30% drop."""
    if abs(scale - 0.5) < 0.02:
        size = "half size"
    elif abs(scale - 0.33) < 0.02:
        size = "one third size"
    else:
        size = f"{scale:.2f}x long size"
    return f"Shorts: on at {size}, only when Bitcoin is under its 200-day average."


def _btc_below_average(frame: dict, window: int = 200) -> dict[str, bool]:
    """True only after 200 closes exist and Bitcoin is under that average."""
    above = _btc_above_average(frame, window)
    dates = frame.get("date") or []
    return {date: index >= window and not above.get(date, False) for index, date in enumerate(dates)}


def open_profit_pct(side: str, entry: float, mark: float) -> float | None:
    """Gain as a fraction of the entry. Shorts gain when the mark falls."""
    if entry <= 0 or mark <= 0:
        return None
    if side == "short":
        return (float(entry) - float(mark)) / float(entry)
    return (float(mark) - float(entry)) / float(entry)


def best_price(side: str, previous: float | None, mark: float) -> float:
    """Lowest mark for a short, highest mark for a long."""
    if previous is None:
        return float(mark)
    if side == "short":
        return min(float(previous), float(mark))
    return max(float(previous), float(mark))


# One candle request. 1m is used only while the gap is under 1,000 minutes.
_CANDLE_REFRESH_MS = 10 * 60 * 1000


def history_interval(span_ms: int) -> tuple[str, int]:
    """1-minute bars for a short gap. Hourly bars once the trade is older than that."""
    span = max(int(span_ms), 60_000)
    minutes = min(1000, int(span / 60_000) + 2)
    if minutes <= 1000 and span <= 1000 * 60_000:
        return "1m", minutes
    hours = min(1000, int(span / 3_600_000) + 2)
    return "1h", max(hours, 1)


def extreme_from_candles(candles: list, side: str) -> float | None:
    """Lowest low for a short, highest high for a long."""
    best = None
    for row in candles or []:
        if not isinstance(row, (list, tuple)) or len(row) < 4:
            continue
        try:
            price = float(row[3] if side == "short" else row[2])
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        if best is None:
            best = price
        elif side == "short":
            best = min(best, price)
        else:
            best = max(best, price)
    return best


def profit_lock_floor(side: str, entry: float, best: float, activate: float, keep: float) -> float | None:
    """Price that banks `keep` of the best gain. None until the gain reaches `activate`."""
    peak = open_profit_pct(side, entry, best)
    if peak is None or peak < activate:
        return None
    locked = keep * peak
    if side == "short":
        return float(entry) * (1.0 - locked)
    return float(entry) * (1.0 + locked)


def profit_lock_should_close(side: str, entry: float, mark: float, best: float, activate: float, keep: float) -> bool:
    """True when the lock is on and the open gain has fallen below `keep` of the peak."""
    peak = open_profit_pct(side, entry, best)
    current = open_profit_pct(side, entry, mark)
    if peak is None or current is None or peak < activate:
        return False
    return current < keep * peak


def _btc_above_average(frame: dict, window: int = 200) -> dict[str, bool]:
    closes = frame.get("close") or []
    dates = frame.get("date") or []
    allowed = {}
    for i, date in enumerate(dates):
        if i < window:
            allowed[date] = False
            continue
        average = sum(closes[i - window : i]) / window
        allowed[date] = closes[i] > average
    return allowed


class EnsembleTrendBot:
    def __init__(self, config, allocated_equity: float, trading_mode: str = "paper") -> None:
        self.config = config
        self.name = config.name
        self.allocated_equity = float(allocated_equity)
        self.equity = float(allocated_equity)
        self.trading_mode = "paper"
        if str(trading_mode).lower() != "paper":
            logger.warning("Ensemble trend refused live mode (%s). Staying on paper.", trading_mode)
        self.running = False
        self.guard: PortfolioGuard | None = None
        self.weights: dict[str, float] = {}
        self.last_prices: dict[str, float] = {}
        self.entry_prices: dict[str, float] = {}
        self.profit_peaks: dict[str, dict] = {}
        self.reentry_block: dict[str, dict] = {}
        self.paper_orders: list[dict] = []
        self._log_events: list[dict] = []
        self.last_decision_date: str | None = None
        self.store = None
        self.status_note = FORWARD_TEST
        if config.parameters.get("shorts"):
            self.status_note = FORWARD_TEST + " " + short_label(float(config.parameters.get("short_scale", 0.5)))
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
        self.profit_peaks = {}
        for symbol, row in (saved.get("profit_peaks") or {}).items():
            if not isinstance(row, dict) or not row.get("best"):
                continue
            item = {"side": str(row.get("side") or ""), "best": float(row["best"])}
            if row.get("from_candles"):
                item["from_candles"] = True
            if row.get("checked_at"):
                item["checked_at"] = int(row["checked_at"])
            self.profit_peaks[symbol] = item
        self.reentry_block = {
            symbol: {"side": str(row.get("side") or ""), "armed": bool(row.get("armed")), "exit_date": row.get("exit_date")}
            for symbol, row in (saved.get("reentry_block") or {}).items()
            if isinstance(row, dict)
        }
        self.paper_orders = list(saved.get("orders") or [])
        if saved.get("equity") is not None:
            self.equity = float(saved["equity"])
        if saved.get("status_note"):
            self.status_note = saved["status_note"]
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
                logger.warning("ensemble_rebalance_failed %s", exc)
            try:
                # Wake hourly, but a new paper trade is allowed only once per daily candle.
                await asyncio.sleep(60 * 60)
            except asyncio.CancelledError:
                raise

    def run_daily_decision(self, coins: dict, decision_date: str) -> list[dict]:
        """Place paper buys and sells for one daily bar. The same date does nothing twice."""
        if not decision_date or decision_date == self.last_decision_date:
            return []
        params = self._params()
        regime = None
        short_regime = None
        if "BTCUSDT" in coins and self.config.parameters.get("regime_filter", True):
            regime = _btc_above_average(coins["BTCUSDT"])
            if self.config.parameters.get("shorts"):
                short_regime = _btc_below_average(coins["BTCUSDT"])
        result = simulate_portfolio(
            coins,
            params,
            initial_equity=max(self.equity, 1.0),
            regime=regime,
            short_regime=short_regime,
            funding_apr=0.10,
        )
        scale = self.guard.exposure_scale(self.name) if self.guard else 1.0
        targets = {symbol: weight * scale for symbol, weight in result.ending_weights.items()}
        targets = self._apply_reentry_block(targets)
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
        short_today = short_regime is not None and short_regime.get(decision_date, False)
        has_short = any(weight < 0 for weight in targets.values())
        has_long = any(weight > 0 for weight in targets.values())
        phrase = short_label(params.short_scale) if self.config.parameters.get("shorts") else ""
        if short_today and has_short:
            self.status_note = f"{FORWARD_TEST} {phrase}"
        elif short_today and not has_long:
            self.status_note = f"{FORWARD_TEST} {phrase} No short signal today."
        elif blocked and not has_long:
            self.status_note = FORWARD_TEST + " Bitcoin is under its 200-day average, so this bot stays in cash."
        elif orders:
            self.status_note = f"{FORWARD_TEST} {phrase} Last daily paper fills: {len(orders)}.".strip()
        else:
            self.status_note = f"{FORWARD_TEST} {phrase} No weight change today.".strip()
        logger.info("ensemble_paper_orders %s", orders)
        self._persist()
        return orders

    def catch_up(self, coins: dict) -> list[dict]:
        """Apply every missed daily bar once, then stop on a date already saved."""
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
                "profit_peaks": self.profit_peaks,
                "reentry_block": self.reentry_block,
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
        if self.guard is not None:
            store.save_blob("portfolio_guard", self.guard.export_state())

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

    def _lock_settings(self) -> tuple[float, float]:
        raw = getattr(self.config, "parameters", {}) or {}
        return (
            float(raw.get("profit_lock_activate_pct", 0.10)),
            float(raw.get("profit_lock_keep", 0.80)),
        )

    def _apply_reentry_block(self, targets: dict[str, float]) -> dict[str, float]:
        """A profit-lock exit stays closed until that side's signal turns off and comes back."""
        chosen = dict(targets)
        for symbol, block in list(self.reentry_block.items()):
            weight = float(chosen.get(symbol, 0) or 0)
            side = "long" if weight > 0 else "short" if weight < 0 else None
            if side != block.get("side"):
                block["armed"] = True
                continue
            if not block.get("armed"):
                chosen[symbol] = 0.0
                continue
            self.reentry_block.pop(symbol, None)
        return chosen

    def protect_profits(self, symbol: str, mark: float | None, stale: bool, now=None) -> bool:
        """Update the best price from candle extremes, or close the whole position.

        A stale mark does nothing. The first good mark is not the best price:
        the low (short) or high (long) since entry is, when those candles load.
        """
        if stale or mark is None or float(mark) <= 0:
            return False
        weight = float(self.weights.get(symbol, 0) or 0)
        if abs(weight) <= 1e-9:
            return False
        side = "long" if weight > 0 else "short"
        entry = self.entry_prices.get(symbol)
        if not entry or float(entry) <= 0:
            return False
        mark = float(mark)
        entry = float(entry)
        from datetime import datetime, timezone

        moment = now or datetime.now(timezone.utc)
        if getattr(moment, "tzinfo", None) is None:
            moment = moment.replace(tzinfo=timezone.utc)
        now_ms = int(moment.timestamp() * 1000)
        old = dict(self.profit_peaks.get(symbol) or {})
        if old.get("side") not in (None, "", side):
            old = {}
        state = dict(old)
        best = None if state.get("best") is None else float(state["best"])
        checked = int(state.get("checked_at") or 0)
        if now_ms - checked >= _CANDLE_REFRESH_MS:
            if state.get("from_candles") and checked:
                start_ms = checked
            else:
                start_ms = self._entry_ms(symbol)
            if start_ms is not None and start_ms < now_ms:
                extreme = self._safe_extreme(symbol, side, int(start_ms), now_ms)
                state["checked_at"] = now_ms
                if extreme is not None and extreme > 0:
                    best = best_price(side, best, extreme)
                    state["from_candles"] = True
        best = best_price(side, best, mark)
        state["side"] = side
        state["best"] = best
        changed = (
            old.get("best") is None
            or float(old.get("best")) != float(best)
            or bool(old.get("from_candles")) != bool(state.get("from_candles"))
        )
        self.profit_peaks[symbol] = state
        activate, keep = self._lock_settings()
        if profit_lock_should_close(side, entry, mark, best, activate, keep):
            self._close_profit_lock(symbol, side, mark, entry, moment, best)
            return True
        if changed:
            self._persist()
        return False

    def _entry_ms(self, symbol: str) -> int | None:
        """When the fill happened. A daily bar's fill is that bar's close."""
        from datetime import datetime, timedelta, timezone

        earliest = None
        for order in self.paper_orders:
            if order.get("symbol") != symbol:
                continue
            text = str(order.get("date") or "")
            if len(text) < 10:
                continue
            try:
                if len(text) >= 10 and "T" not in text[:11]:
                    # The bar is labeled by its open. The paper fill is the close.
                    moment = datetime.strptime(text[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    moment = moment + timedelta(days=1)
                else:
                    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                continue
            if earliest is None or moment < earliest:
                earliest = moment
        if earliest is None:
            return None
        if earliest.tzinfo is None:
            earliest = earliest.replace(tzinfo=timezone.utc)
        return int(earliest.timestamp() * 1000)

    def _safe_extreme(self, symbol: str, side: str, start_ms: int, now_ms: int) -> float | None:
        fetch = getattr(self, "_candle_fetcher", None)
        if fetch is None:
            from core.public_klines import fetch_public_klines

            fetch = fetch_public_klines
        interval, limit = history_interval(now_ms - start_ms)
        try:
            rows = fetch(symbol, interval, limit, start_ms)
        except TypeError:
            try:
                rows = fetch(symbol, interval, limit)
            except Exception as exc:
                logger.warning("profit_lock_candles_failed %s", exc)
                return None
        except Exception as exc:
            logger.warning("profit_lock_candles_failed %s", exc)
            return None
        return extreme_from_candles(rows or [], side)

    def profit_lock_view(self, symbol: str) -> dict:
        """Floor price and a plain sentence for the dashboard. Empty until the lock is on."""
        weight = float(self.weights.get(symbol, 0) or 0)
        if abs(weight) <= 1e-9:
            return {}
        side = "long" if weight > 0 else "short"
        entry = self.entry_prices.get(symbol)
        best = (self.profit_peaks.get(symbol) or {}).get("best")
        if not entry or best is None:
            return {"profit_lock": "Profit lock is off until the gain reaches 10%."}
        activate, keep = self._lock_settings()
        floor = profit_lock_floor(side, float(entry), float(best), activate, keep)
        if floor is None:
            return {"profit_lock": "Profit lock is off until the gain reaches 10%."}
        kept = int(round(keep * 100))
        if side == "short":
            sentence = (
                f"Closes this short if the price rises to {floor:,.2f}. "
                f"That keeps {kept}% of the best gain."
            )
        else:
            sentence = (
                f"Closes this long if the price falls to {floor:,.2f}. "
                f"That keeps {kept}% of the best gain."
            )
        return {"floor_price": round(floor, 8), "profit_lock": sentence}

    def _close_profit_lock(self, symbol: str, side: str, mark: float, entry: float, now, best: float) -> None:
        from datetime import datetime, timezone

        moment = now or datetime.now(timezone.utc)
        if getattr(moment, "tzinfo", None) is None:
            moment = moment.replace(tzinfo=timezone.utc)
        moment = moment.astimezone(timezone.utc)
        day = moment.strftime("%Y-%m-%d")
        stamp = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
        activate, keep = self._lock_settings()
        floor = profit_lock_floor(side, entry, float(best), activate, keep)
        # The same exit cost as a daily close: fee plus slippage, on the worse side of the mark.
        cost = self._params().cost
        fill = mark * (1.0 + cost) if side == "short" else mark * (1.0 - cost)
        old_weight = float(self.weights.get(symbol, 0) or 0)
        self._log_events.extend(
            events_for_weight_change(
                bot=self.name,
                symbol=symbol,
                old_weight=old_weight,
                new_weight=0.0,
                equity=book_equity(self.allocated_equity, self.equity),
                price=fill,
                entry_price=entry,
                reason="profit_lock",
                decision_date=day,
                recorded_at=stamp,
                best_price=float(best),
                floor_price=floor,
            )
        )
        self.paper_orders.append(
            {
                "symbol": symbol,
                "side": "buy" if side == "short" else "sell",
                "usd": round(abs(old_weight) * book_equity(self.allocated_equity, self.equity), 2),
                "price": fill,
                "signal_price": mark,
                "mode": "paper",
                "date": day,
                "reason": "profit_lock",
            }
        )
        self.paper_orders = self.paper_orders[-400:]
        self.weights[symbol] = 0.0
        self.entry_prices.pop(symbol, None)
        self.profit_peaks.pop(symbol, None)
        self.last_prices[symbol] = mark
        self.reentry_block[symbol] = {"side": side, "armed": False, "exit_date": day}
        self._flush_log()
        self._persist()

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

    def _params(self) -> EnsembleParams:
        raw = self.config.parameters
        gross = min(float(raw.get("gross_cap", 1.0)), MAX_GROSS_LEVERAGE)
        per_coin = min(float(raw.get("per_coin_cap", 0.35)), MAX_GROSS_LEVERAGE)
        return EnsembleParams(
            target_vol=float(raw.get("target_vol", 0.25)),
            vol_lookback=int(raw.get("vol_lookback", 90)),
            rebalance_band=float(raw.get("rebalance_band", 0.20)),
            fee=float(raw.get("fee_rate", 0.001)),
            slippage=float(raw.get("slippage_rate", 0.001)),
            per_coin_cap=per_coin,
            gross_cap=gross,
            max_model_weight=min(float(raw.get("max_model_weight", gross)), MAX_GROSS_LEVERAGE),
            short_scale=min(1.0, max(0.0, float(raw.get("short_scale", 1.0)))),
        )
