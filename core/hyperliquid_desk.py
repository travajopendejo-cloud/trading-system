"""Hyperliquid perps paper desk. Public prices only. No keys and no live orders.

The desk started with $1,000. A recorded paper deposit on 13 Dec 2026 adds
$4,000, so the stake put in is $5,000. That deposit is capital, not a profit.
Leverage stays at or below 10x. A stop is sized so a hit loses at most 1.5% of
the desk. Meme bots are not part of this.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

logger = logging.getLogger(__name__)

INFO_URL = "https://api.hyperliquid.xyz/info"
COINS = ("BTC", "ETH", "SOL", "HYPE")
DESK_CAPITAL = 1000.0
# Paper capital added after the desk was already trading. The id makes the
# credit one-time. The timestamp is the owner's decision, not the restart.
STAKE_TOP_UPS = (
    {
        "id": "2026-12-13-top-up",
        "amount": 4000.0,
        "at": "2026-12-13T18:00:00Z",
        "note": "paper capital top-up",
    },
)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MAX_LEVERAGE = 10.0
RISK_FRACTION = 0.015
PROBATION_RISK = 0.0075
TAKER_FEE = 0.00045
MAINTENANCE = 0.01
TREND_LOOKBACK = 20
REVERT_LOOKBACK = 20
TREND_STOP = 0.04
REVERT_STOP = 0.03


def post_info(body: dict, timeout: float = 8.0) -> Any:
    from core.outbound import post_json

    return post_json(INFO_URL, body, timeout=timeout)


def candle_start_ms(existing: list, end_ms: int) -> int:
    """Ask only for bars after the last one we stored. A cold book gets ten days."""
    if existing:
        try:
            last = int(existing[-1].get("t") or 0)
        except (TypeError, ValueError):
            last = 0
        if last > 0:
            return last + 1
    return int(end_ms) - 240 * 3600 * 1000


def parse_contexts(payload: Any) -> dict[str, dict[str, float]]:
    """Mid price and hourly funding for the four coins. Missing coins are omitted."""
    if not isinstance(payload, list) or len(payload) < 2:
        return {}
    meta = payload[0] if isinstance(payload[0], dict) else {}
    universe = meta.get("universe") or []
    ctxs = payload[1] if isinstance(payload[1], list) else []
    found: dict[str, dict[str, float]] = {}
    for item, ctx in zip(universe, ctxs):
        if not isinstance(item, dict) or not isinstance(ctx, dict):
            continue
        name = str(item.get("name") or "")
        if name not in COINS:
            continue
        try:
            mid = float(ctx.get("midPx") or ctx.get("markPx") or 0)
            funding = float(ctx.get("funding") or 0)
        except (TypeError, ValueError):
            continue
        if mid > 0:
            found[name] = {"mid": mid, "funding": funding}
    return found


def parse_candles(payload: Any) -> list[dict[str, float]]:
    rows = []
    if not isinstance(payload, list):
        return rows
    for row in payload:
        if not isinstance(row, dict):
            continue
        try:
            rows.append(
                {
                    "t": int(row.get("t") or 0),
                    "h": float(row["h"]),
                    "l": float(row["l"]),
                    "c": float(row["c"]),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return rows


def _money(amount: float) -> str:
    if abs(float(amount) - round(float(amount))) < 0.001:
        return f"${float(amount):,.0f}"
    return f"${float(amount):,.2f}"


def stake_text(contributed: float, deposits: list) -> str:
    """'Stake $5,000 (incl. $4,000 top-up on Dec 13)'."""
    line = f"Stake {_money(contributed)}"
    rows = [row for row in deposits if isinstance(row, dict)]
    if not rows:
        return line
    amount = sum(float(row.get("amount") or 0) for row in rows)
    stamp = str(rows[-1].get("at") or "")
    when = stamp[:10]
    try:
        day = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        when = f"{_MONTHS[day.month - 1]} {day.day}"
    except ValueError:
        pass
    return f"{line} (incl. {_money(amount)} top-up on {when})"


def position_notional(
    equity: float,
    stop_pct: float,
    scale: float = 1.0,
    risk_fraction: float | None = None,
) -> float:
    """Dollar size whose stop loses at most the risk fraction of desk equity, never above 10x.

    Size is risk_fraction * equity / stop_pct, then the 10x leverage ceiling.
    There is no separate dollar cap. On $1,000 of equity, normal mode is $500
    at a 3% stop and $375 at a 4% stop (half of that on probation). The same
    fractions apply after the stake top-up, because size follows equity. A
    $1,000 notional at those stops on a $1,000 stake would lose 3% or 4%,
    which is past the 1.5% rule, so the size stays on the risk budget.

    ``scale`` is the portfolio guard. After a 10% account drawdown it is 0.5
    and the leverage ceiling falls from 10x to 5x. A size already under that
    ceiling, which the 3% and 4% stops are, does not shrink further.
    """
    if equity <= 0 or stop_pct <= 0 or scale <= 0:
        return 0.0
    risk = RISK_FRACTION if risk_fraction is None else float(risk_fraction)
    risk_size = (risk * float(equity)) / float(stop_pct)
    cap = MAX_LEVERAGE * float(equity) * min(1.0, float(scale))
    return min(risk_size, cap)


def stop_price(entry: float, side: str, stop_pct: float) -> float:
    if side == "short":
        return entry * (1.0 + stop_pct)
    return entry * (1.0 - stop_pct)


def liquidation_price(entry: float, side: str, notional: float, equity: float) -> float | None:
    """Price where the loss leaves only the maintenance margin."""
    if entry <= 0 or notional <= 0 or equity <= 0:
        return None
    buffer = equity / notional - MAINTENANCE
    if buffer <= 0:
        return entry
    if side == "short":
        return entry * (1.0 + buffer)
    return entry * (1.0 - buffer)


def trend_signal(highs: list[float], lows: list[float], closes: list[float], lookback: int = TREND_LOOKBACK) -> str | None:
    """Donchian breakout in both directions. No Bitcoin regime filter."""
    if len(closes) < lookback + 1 or len(highs) < lookback + 1 or len(lows) < lookback + 1:
        return None
    prior_high = max(highs[-(lookback + 1) : -1])
    prior_low = min(lows[-(lookback + 1) : -1])
    last = closes[-1]
    if last > prior_high:
        return "long"
    if last < prior_low:
        return "short"
    return None


def mean_reversion_signal(closes: list[float], lookback: int = REVERT_LOOKBACK) -> str | None:
    if len(closes) < lookback:
        return None
    window = closes[-lookback:]
    mean = sum(window) / lookback
    var = sum((price - mean) ** 2 for price in window) / lookback
    std = var ** 0.5
    if std <= 0:
        return None
    zscore = (closes[-1] - mean) / std
    if zscore <= -1:
        return "long"
    if zscore >= 1:
        return "short"
    return None


def choose_signal(
    highs: list[float],
    lows: list[float],
    closes: list[float],
    trend_lookback: int = TREND_LOOKBACK,
    revert_lookback: int = REVERT_LOOKBACK,
) -> tuple[str | None, str | None]:
    """Trend first, in either direction. Mean reversion only when trend is flat."""
    trend = trend_signal(highs, lows, closes, trend_lookback)
    if trend:
        return trend, "trend"
    revert = mean_reversion_signal(closes, revert_lookback)
    if revert:
        return revert, "mean_reversion"
    return None, None


def _unrealized(position: dict, mark: float) -> float:
    entry = float(position["entry"])
    notional = float(position["notional"])
    if entry <= 0 or mark <= 0:
        return 0.0
    move = (mark - entry) / entry
    if position["side"] == "short":
        move = -move
    return notional * move


class HyperliquidDesk:
    def __init__(self, store_getter: Callable[[], Any] | None = None, guard: Any = None) -> None:
        self.store_getter = store_getter
        self.guard = guard
        self.initial = DESK_CAPITAL
        self.cash = DESK_CAPITAL
        self.deposits: list[dict] = []
        self.positions: dict[str, dict] = {}
        self.long_realized = 0.0
        self.short_realized = 0.0
        self.fees_paid = 0.0
        self.funding_paid = 0.0
        self.closed: list[dict] = []
        self.research_paused = False
        self.risk_paused = False
        self.owner_paused = False
        self.probation = False
        self.brake_baseline: float | None = None
        self.brake_baseline_set_at: str | None = None
        self.params = {
            "trend_lookback": TREND_LOOKBACK,
            "revert_lookback": REVERT_LOOKBACK,
            "trend_stop": TREND_STOP,
            "revert_stop": REVERT_STOP,
        }
        self.candles: dict[str, list[dict]] = {}
        self.last_quotes: dict[str, dict] = {}
        self.quotes_stale = False
        self._funding: dict[str, dict] = {}
        self._last_funding_at: datetime | None = None
        self._loaded = False
        self._last_candle_pull: datetime | None = None

    @property
    def deposited(self) -> float:
        return sum(float(row.get("amount") or 0) for row in self.deposits)

    @property
    def contributed(self) -> float:
        """Original stake plus recorded paper deposits. This is the return base."""
        return float(self.initial) + self.deposited

    @property
    def risk_fraction(self) -> float:
        return PROBATION_RISK if self.probation else RISK_FRACTION

    @property
    def mode(self) -> str:
        if self.owner_paused or self.risk_paused or self.research_paused:
            return "paused"
        if self.probation:
            return "probation"
        return "active"

    @property
    def pause_level(self) -> float | None:
        if self.brake_baseline is None:
            return None
        return round(float(self.brake_baseline) * 0.85, 2)

    def apply_research_mode(self, mode: str) -> None:
        """Research may put the book on probation. It cannot lift a drawdown pause."""
        if mode == "probation":
            self.research_paused = False
            self.probation = True
        elif mode == "paused":
            self.research_paused = True
            self.probation = False
        else:
            self.research_paused = False
            self.probation = False

    def mark_equity(self, quotes: dict[str, dict] | None = None) -> float:
        marks = self.last_quotes if quotes is None else quotes
        unrealized = 0.0
        for coin, position in self.positions.items():
            mark = (marks.get(coin) or {}).get("mid")
            if mark:
                unrealized += _unrealized(position, float(mark))
        return self.cash + unrealized

    def side_pnl(self, quotes: dict[str, dict]) -> tuple[float, float]:
        long_pnl = self.long_realized
        short_pnl = self.short_realized
        for coin, position in self.positions.items():
            mark = (quotes.get(coin) or {}).get("mid")
            if not mark:
                continue
            gain = _unrealized(position, float(mark))
            if position["side"] == "short":
                short_pnl += gain
            else:
                long_pnl += gain
        return long_pnl, short_pnl

    def on_market(self, quotes: dict[str, dict], candles: dict[str, list[dict]] | None, now: datetime) -> None:
        """Apply funding, stops, liquidations, then new paper signals. Network-free."""
        self.last_quotes = quotes
        scale = 1.0
        if self.guard is not None:
            scale = float(self.guard.exposure_scale("hyperliquid"))
        self._apply_funding(quotes, now)
        self._exit_risk(quotes, now)
        self._sync_guard(quotes, now)
        if self.owner_paused:
            self._flatten(quotes, now, "pause")
        elif self.risk_paused or self.research_paused or (self.guard is not None and self.guard.exposure_scale("hyperliquid") == 0):
            self._flatten(quotes, now, "paused")
        elif scale > 0 and candles:
            self._open_signals(quotes, candles, scale, now)
        self._sync_guard(quotes, now)
        self._persist()

    def adopt_quotes(self, quote_fn) -> None:
        """Copy the shared live marks onto the desk. A miss keeps the previous mid."""
        now = datetime.now(timezone.utc)
        updated: dict[str, dict] = {}
        any_fresh = False
        for coin in COINS:
            previous = dict(self.last_quotes.get(coin) or {})
            try:
                mark = quote_fn(coin) or {}
            except Exception:
                mark = {}
            price = mark.get("price")
            fresh = bool(price) and not mark.get("stale")
            if price:
                any_fresh = any_fresh or fresh
                updated[coin] = {
                    "mid": float(price),
                    "funding": float(previous.get("funding") or 0),
                    "at": now if fresh else previous.get("at") or now,
                    "stale": not fresh,
                }
            elif previous.get("mid"):
                previous["stale"] = True
                updated[coin] = previous
        self.last_quotes = updated
        self.quotes_stale = not any_fresh

    def refresh_from_public(self, now: datetime | None = None) -> None:
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        contexts: dict[str, dict] = {}
        funding_due = self._last_funding_at is None or (moment - self._last_funding_at).total_seconds() >= 3600
        if funding_due:
            try:
                contexts = parse_contexts(post_info({"type": "metaAndAssetCtxs"}))
                self._funding = contexts
                self._last_funding_at = moment
            except Exception as exc:
                logger.info("Hyperliquid funding unavailable: %s", exc)
                contexts = dict(getattr(self, "_funding", {}) or {})
        else:
            contexts = dict(getattr(self, "_funding", {}) or {})
        from core.live_prices import quote, refresh

        refresh(force=True)
        self.adopt_quotes(quote)
        for coin, ctx in contexts.items():
            row = self.last_quotes.get(coin)
            if row is None:
                continue
            try:
                row["funding"] = float(ctx.get("funding") or 0)
            except (TypeError, ValueError):
                pass
        if self.quotes_stale or not self.last_quotes:
            self._sync_guard(self.last_quotes, moment)
            self._persist()
            return
        quotes = self.last_quotes
        candles = self.candles
        if self._last_candle_pull is None or (moment - self._last_candle_pull).total_seconds() >= 3600:
            fetched: dict[str, list[dict]] = {}
            end = int(moment.timestamp() * 1000)
            for coin in COINS:
                try:
                    payload = post_info(
                        {
                            "type": "candleSnapshot",
                            "req": {
                                "coin": coin,
                                "interval": "1h",
                                "startTime": candle_start_ms(self.candles.get(coin) or [], end),
                                "endTime": end,
                            },
                        }
                    )
                    fresh = parse_candles(payload)
                    by_time = {int(bar["t"]): bar for bar in (self.candles.get(coin) or []) if bar.get("t") is not None}
                    for bar in fresh:
                        try:
                            by_time[int(bar["t"])] = bar
                        except (TypeError, ValueError):
                            continue
                    fetched[coin] = [by_time[stamp] for stamp in sorted(by_time)][-300:]
                except Exception as exc:
                    logger.info("Hyperliquid candles unavailable for %s: %s", coin, exc)
                    if self.candles.get(coin):
                        fetched[coin] = self.candles[coin]
            if fetched:
                self.candles = fetched
                candles = fetched
                self._last_candle_pull = moment
        self._stamp_live_closes(quotes)
        self.on_market(quotes, candles, moment)

    def _stamp_live_closes(self, quotes: dict[str, dict]) -> None:
        """The newest candle close follows the live mark, so the signal does too."""
        for coin, bars in self.candles.items():
            quote = quotes.get(coin) or {}
            mid = quote.get("mid")
            if not bars or not mid or quote.get("stale"):
                continue
            last = bars[-1]
            price = float(mid)
            last["c"] = price
            last["h"] = max(float(last.get("h") or price), price)
            last["l"] = min(float(last.get("l") or price), price)

    def status(self, quotes: dict[str, dict] | None = None) -> dict[str, Any]:
        marks = self.last_quotes if quotes is None else quotes
        self._sync_guard(marks)
        long_pnl, short_pnl = self.side_pnl(marks)
        equity = self.mark_equity(marks)
        paused = self.owner_paused or self.risk_paused or self.research_paused
        if self.guard is not None and "hyperliquid" in self.guard.paused_bots:
            paused = True
        now = datetime.now(timezone.utc)
        rows = []
        for coin, position in self.positions.items():
            quote = marks.get(coin) or {}
            mark = quote.get("mid")
            stamp = quote.get("at")
            age = None
            if isinstance(stamp, datetime):
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                age = max(0, int((now - stamp.astimezone(timezone.utc)).total_seconds()))
            stale = True if not mark else bool(quote.get("stale"))
            rows.append(
                {
                    "bot": "hyperliquid",
                    "symbol": coin,
                    "side": position["side"],
                    "amount": round(position["notional"] / position["entry"], 8),
                    "notional": round(position["notional"], 2),
                    "entry_price": position["entry"],
                    "mark_price": None if not mark else float(mark),
                    "stale": stale,
                    "price_age_seconds": age,
                    "leverage": round(position["leverage"], 2),
                    "stop": position["stop"],
                    "signal": position["signal"],
                }
            )
        wins = sum(1 for row in self.closed if row["pnl"] > 0)
        realized = self.long_realized + self.short_realized
        open_pnl = equity - self.cash
        contributed = self.contributed
        return_pct = None if contributed <= 0 else round((equity - contributed) / contributed * 100.0, 2)
        return {
            "label": "Paper forward test",
            "equity": round(equity, 2),
            "equity_includes_open_trades": True,
            "initial": self.initial,
            "contributed": round(contributed, 2),
            "deposited": round(self.deposited, 2),
            "deposits": [dict(row) for row in self.deposits],
            "stake_line": stake_text(contributed, self.deposits),
            "return_pct": return_pct,
            "realized_pnl": round(realized, 2),
            "open_pnl": round(open_pnl, 2),
            "long_pnl": round(long_pnl, 2),
            "short_pnl": round(short_pnl, 2),
            "win_rate_pct": None if not self.closed else round(100.0 * wins / len(self.closed), 1),
            "fees_paid": round(self.fees_paid, 4),
            "funding_paid": round(self.funding_paid, 4),
            "closed_trades": len(self.closed),
            "paused": paused,
            "mode": self.mode,
            "brake_baseline": None if self.brake_baseline is None else round(float(self.brake_baseline), 2),
            "brake_baseline_set_at": self.brake_baseline_set_at,
            "pause_level": self.pause_level,
            "prices_stale": any(row["stale"] for row in rows),
            "max_leverage": MAX_LEVERAGE,
            "positions": rows,
        }

    def _book(self, coin: str, position: dict, amount: float) -> None:
        if position["side"] == "short":
            self.short_realized += amount
        else:
            self.long_realized += amount
        self.cash += amount

    def _apply_funding(self, quotes: dict[str, dict], now: datetime) -> None:
        for coin, position in list(self.positions.items()):
            quote = quotes.get(coin) or {}
            rate = float(quote.get("funding") or 0)
            previous = position.get("funded_at") or position["opened_at"]
            hours = int((now - previous).total_seconds() // 3600)
            if hours <= 0:
                continue
            payment = position["notional"] * rate * hours
            if position["side"] == "short":
                payment = -payment
            self.funding_paid += payment
            self._book(coin, position, -payment)
            position["funded_at"] = previous + _hours(hours)

    def _exit_risk(self, quotes: dict[str, dict], now: datetime) -> None:
        equity = max(self.mark_equity(quotes), 1.0)
        for coin, position in list(self.positions.items()):
            quote = quotes.get(coin) or {}
            mark = quote.get("mid")
            if not mark or quote.get("stale"):
                continue
            mark = float(mark)
            liq = liquidation_price(position["entry"], position["side"], position["notional"], equity)
            if liq is not None and _crossed(position["side"], mark, liq):
                self._close(coin, liq, now, "liquidation")
                continue
            if _crossed(position["side"], mark, position["stop"]):
                exit_price = mark if _worse(position["side"], mark, position["stop"]) else position["stop"]
                self._close(coin, exit_price, now, "stop")

    def _flatten(self, quotes: dict[str, dict], now: datetime, reason: str) -> None:
        for coin, position in list(self.positions.items()):
            quote = quotes.get(coin) or {}
            mark = quote.get("mid")
            if not mark or quote.get("stale"):
                continue
            self._close(coin, float(mark), now, reason)

    def _open_signals(self, quotes: dict[str, dict], candles: dict[str, list[dict]], scale: float, now: datetime) -> None:
        equity = self.mark_equity(quotes)
        for coin in COINS:
            if coin in self.positions:
                continue
            bars = candles.get(coin) or []
            needed = max(int(self.params["trend_lookback"]), int(self.params["revert_lookback"])) + 1
            if len(bars) < needed:
                continue
            side, signal = choose_signal(
                [bar["h"] for bar in bars],
                [bar["l"] for bar in bars],
                [bar["c"] for bar in bars],
                int(self.params["trend_lookback"]),
                int(self.params["revert_lookback"]),
            )
            quote = quotes.get(coin) or {}
            mark = quote.get("mid")
            if side is None or signal is None or not mark or quote.get("stale"):
                continue
            stop_pct = float(self.params["trend_stop"] if signal == "trend" else self.params["revert_stop"])
            notional = position_notional(equity, stop_pct, scale, self.risk_fraction)
            if notional <= 0:
                continue
            entry = float(mark)
            fee = notional * TAKER_FEE
            self.fees_paid += fee
            self._book(coin, {"side": side}, -fee)
            self.positions[coin] = {
                "side": side,
                "signal": signal,
                "entry": entry,
                "notional": notional,
                "stop": stop_price(entry, side, stop_pct),
                "stop_pct": stop_pct,
                "leverage": notional / equity if equity > 0 else 0.0,
                "opened_at": now,
                "funded_at": now,
            }
            self._log(coin, self.positions[coin], "open", entry, None, now)

    def _close(self, coin: str, price: float, now: datetime, reason: str) -> None:
        position = self.positions.get(coin)
        if position is None:
            return
        exit_fee = position["notional"] * TAKER_FEE
        self.fees_paid += exit_fee
        gain = _unrealized(position, price) - exit_fee
        self._book(coin, position, gain)
        self.closed.append({"side": position["side"], "pnl": gain, "signal": position.get("signal") or ""})
        self.closed = self.closed[-200:]
        self._log(coin, position, "close", price, gain, now, reason)
        self.positions.pop(coin, None)

    def _marks_ready(self, quotes: dict[str, dict]) -> bool:
        for coin in self.positions:
            if not (quotes.get(coin) or {}).get("mid"):
                return False
        return True

    def apply_top_ups(self, quotes: dict[str, dict] | None = None) -> bool:
        """Credit each new paper deposit once, and scale the brake with it.

        Cash increases by the deposit. Realized P&L, closes, and probation do
        not. If a brake baseline already exists, it is multiplied by
        (equity after / equity before), so the percent gap to the 15% pause
        stays the same. A deposit cannot trip the brake or give it more room.
        """
        seen = {str(row.get("id")) for row in self.deposits}
        pending = [row for row in STAKE_TOP_UPS if row["id"] not in seen]
        if not pending:
            return False
        marks = self.last_quotes if quotes is None else quotes
        if not self._marks_ready(marks):
            return False
        equity_before = self.mark_equity(marks)
        if equity_before <= 0:
            return False
        added = sum(float(row["amount"]) for row in pending)
        baseline_before = None if self.brake_baseline is None else float(self.brake_baseline)
        baseline_after = None
        if baseline_before is not None:
            baseline_after = round(baseline_before * ((equity_before + added) / equity_before), 2)
            self.brake_baseline = baseline_after
        for row in pending:
            self.deposits.append(
                {
                    "id": row["id"],
                    "amount": float(row["amount"]),
                    "at": row["at"],
                    "note": row.get("note") or "",
                    "equity_before": round(equity_before, 2),
                    "baseline_before": None if baseline_before is None else round(baseline_before, 2),
                    "baseline_after": baseline_after,
                }
            )
        self.cash += added
        self._persist()
        return True

    def _sync_guard(self, quotes: dict[str, dict], now: datetime | None = None) -> None:
        """15% desk brake from the saved baseline. Checked in probation and after a restart."""
        if not self._marks_ready(quotes):
            return
        self.apply_top_ups(quotes)
        equity = self.mark_equity(quotes)
        if equity <= 0:
            return
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if self.brake_baseline is None:
            self.brake_baseline = round(float(equity), 2)
            self.brake_baseline_set_at = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.risk_paused = False
            if self.guard is not None and not self.owner_paused:
                self.guard.paused_bots.discard("hyperliquid")
            self._pin_guard(equity)
            self._persist()
            return
        if not self.risk_paused and equity <= float(self.brake_baseline) * 0.85:
            self.risk_paused = True
            self._persist()
        self._pin_guard(equity)

    def _pin_guard(self, equity: float) -> None:
        """The desk peak is the baseline, not whatever equity the process first saw."""
        if self.guard is None or self.brake_baseline is None:
            return
        self.guard.bot_equity["hyperliquid"] = float(equity)
        self.guard.bot_peak["hyperliquid"] = float(self.brake_baseline)
        if self.risk_paused or self.owner_paused:
            self.guard.paused_bots.add("hyperliquid")

    def _log(self, coin: str, position: dict, action: str, price: float, pnl: float | None, now: datetime, reason: str = "") -> None:
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        label = reason or position.get("signal") or "hyperliquid"
        store.append_trade_events(
            [
                {
                    "event_key": f"hyperliquid|{coin}|{action}|{stamp}|{position.get('signal')}",
                    "recorded_at": stamp,
                    "bot": "hyperliquid",
                    "symbol": coin,
                    "side": position["side"],
                    "action": action,
                    "amount": round(position["notional"] / position["entry"], 8) if position.get("entry") else 0.0,
                    "price": round(price, 8),
                    "notional_usd": round(position["notional"], 2),
                    "realized_pnl": None if pnl is None else round(pnl, 4),
                    "reason": label,
                    "backfilled": False,
                }
            ]
        )

    def _persist(self) -> None:
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        rows = []
        for coin, position in self.positions.items():
            saved = dict(position)
            saved["coin"] = coin
            saved["opened_at"] = position["opened_at"].isoformat()
            saved["funded_at"] = position["funded_at"].isoformat()
            rows.append(saved)
        store.save_blob(
            "hyperliquid_desk",
            {
                "cash": self.cash,
                "long_realized": self.long_realized,
                "short_realized": self.short_realized,
                "params": self.params,
                "research_paused": self.research_paused,
                "risk_paused": self.risk_paused,
                "owner_paused": self.owner_paused,
                "probation": self.probation,
                "brake_baseline": self.brake_baseline,
                "brake_baseline_set_at": self.brake_baseline_set_at,
                "fees_paid": self.fees_paid,
                "funding_paid": self.funding_paid,
                "closed": self.closed,
                "deposits": self.deposits,
                "positions": rows,
            },
        )

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        saved = store.load_blob("hyperliquid_desk")
        if not isinstance(saved, dict):
            return
        self.cash = float(saved.get("cash", self.cash))
        self.long_realized = float(saved.get("long_realized", 0))
        self.short_realized = float(saved.get("short_realized", 0))
        self.research_paused = bool(saved.get("research_paused", False))
        self.risk_paused = bool(saved.get("risk_paused", False))
        self.owner_paused = bool(saved.get("owner_paused", False))
        self.probation = bool(saved.get("probation", False))
        if saved.get("brake_baseline") is not None:
            self.brake_baseline = float(saved["brake_baseline"])
        self.brake_baseline_set_at = saved.get("brake_baseline_set_at")
        self.fees_paid = float(saved.get("fees_paid", 0))
        self.funding_paid = float(saved.get("funding_paid", 0))
        self.closed = list(saved.get("closed") or [])[-200:]
        self.deposits = [dict(row) for row in (saved.get("deposits") or []) if isinstance(row, dict)]
        if isinstance(saved.get("params"), dict):
            self.params.update(saved["params"])
        self.positions = {}
        for row in saved.get("positions") or []:
            coin = row.get("coin")
            if not coin:
                continue
            self.positions[coin] = {
                "side": row["side"],
                "signal": row.get("signal") or "",
                "entry": float(row["entry"]),
                "notional": float(row["notional"]),
                "stop": float(row["stop"]),
                "stop_pct": float(row.get("stop_pct") or 0),
                "leverage": float(row.get("leverage") or 0),
                "opened_at": datetime.fromisoformat(row["opened_at"]),
                "funded_at": datetime.fromisoformat(row.get("funded_at") or row["opened_at"]),
            }
        self._apply_saved_research()
        self._restore_owner_pause()
        self.apply_top_ups()
        self._persist()

    def apply_owner_pause_decision(self) -> None:
        """Keep the owner's pause. Research and a restart cannot lift it.

        The first deploy records the decision. Later loads restore it from the
        desk book. Only a later owner decision that writes paused=false can
        clear it.
        """
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        saved = store.load_blob("hyperliquid_owner_pause")
        if isinstance(saved, dict) and saved.get("paused") is False:
            self.owner_paused = False
            return
        if not isinstance(saved, dict) or not saved.get("paused"):
            store.save_blob(
                "hyperliquid_owner_pause",
                {
                    "paused": True,
                    "reason": "pause",
                    "note": "Owner pause. Close the open paper positions and do not open new ones until the owner unpauses.",
                },
            )
        self.owner_paused = True
        if self.guard is not None:
            self.guard.paused_bots.add("hyperliquid")
        self._persist()

    def _restore_owner_pause(self) -> None:
        """A recorded owner pause stays on across restarts. Research cannot clear it."""
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        saved = store.load_blob("hyperliquid_owner_pause")
        if not isinstance(saved, dict) or "paused" not in saved:
            return
        self.owner_paused = bool(saved.get("paused"))
        if self.owner_paused and self.guard is not None:
            self.guard.paused_bots.add("hyperliquid")

    def _apply_saved_research(self) -> None:
        """A book paused only for a small sample goes back to probation on startup."""
        from core.hyperliquid_research import mode_from_result

        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        saved = store.load_blob("hyperliquid_research")
        mode = mode_from_result(saved if isinstance(saved, dict) else None)
        if mode is None:
            return
        self.apply_research_mode(mode)
        if isinstance(saved, dict) and saved.get("mode") != mode:
            saved = dict(saved)
            saved["mode"] = mode
            store.save_blob("hyperliquid_research", saved)


def _hours(count: int):
    from datetime import timedelta

    return timedelta(hours=count)


def _crossed(side: str, mark: float, level: float) -> bool:
    if side == "short":
        return mark >= level
    return mark <= level


def _worse(side: str, mark: float, level: float) -> bool:
    """True when the mark is beyond the stop, so the fill is the mark."""
    if side == "short":
        return mark > level
    return mark < level
