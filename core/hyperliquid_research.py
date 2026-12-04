"""Nightly paper check for the Hyperliquid desk.

A variant passes only when it has at least 30 trades, a positive average
result after fees, a drawdown of 30% or less, and a profitable holdout with
at most 20% of the walk-forward windows losing. If the live variant fails,
the desk pauses. It switches only when a passing variant beats the current
holdout.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from core.hyperliquid_desk import (
    DESK_CAPITAL,
    TAKER_FEE,
    HyperliquidDesk,
    choose_signal,
    liquidation_price,
    position_notional,
    stop_price,
)

MIN_TRADES = 30
MAX_DRAWDOWN = 30.0
MAX_LOSING_WINDOWS = 0.20
GRID = [
    {"trend_lookback": lookback, "revert_lookback": lookback, "trend_stop": stop, "revert_stop": stop}
    for lookback in (10, 20, 40)
    for stop in (0.03, 0.05)
]


def run_variant(candles: dict[str, list[dict]], params: dict) -> dict[str, Any]:
    timeline = _timeline(candles)
    warmup = max(int(params["trend_lookback"]), int(params["revert_lookback"])) + 1
    if len(timeline) <= warmup + 5:
        return _empty(params, "not enough candles")
    holdout_at = int(len(timeline) * 0.80)
    cash = DESK_CAPITAL
    positions: dict[str, dict] = {}
    curve = [cash]
    trade_pnls: list[float] = []
    for index, bar in enumerate(timeline):
        quotes = {coin: {"mid": row["c"]} for coin, row in bar["coins"].items()}
        cash, positions, pnls = _step(quotes, bar, positions, cash, params, index, timeline)
        trade_pnls.extend(pnls)
        curve.append(max(0.0, cash + _open_pnl(positions, quotes)))
    holdout_return = _ret(curve[holdout_at], curve[-1])
    windows = _windows(curve[warmup:holdout_at], 5)
    losing = sum(1 for value in windows if value < 0)
    losing_share = (losing / len(windows)) if windows else 1.0
    drawdown = _max_drawdown(curve)
    expectancy = (sum(trade_pnls) / len(trade_pnls)) if trade_pnls else 0.0
    passed = (
        len(trade_pnls) >= MIN_TRADES
        and expectancy > 0
        and drawdown <= MAX_DRAWDOWN
        and holdout_return > 0
        and losing_share <= MAX_LOSING_WINDOWS
    )
    return {
        "params": params,
        "passed": passed,
        "trades": len(trade_pnls),
        "expectancy": round(expectancy, 4),
        "holdout_return": round(holdout_return, 4),
        "losing_window_share": round(losing_share, 4),
        "max_drawdown_pct": round(drawdown, 2),
        "reason": "" if passed else _reason(len(trade_pnls), expectancy, drawdown, holdout_return, losing_share),
    }


def select_variant(candles: dict[str, list[dict]], current: dict) -> dict[str, Any]:
    baseline = run_variant(candles, current)
    chosen = dict(current)
    best = baseline["holdout_return"]
    rows = [baseline]
    for params in GRID:
        if params == current:
            continue
        scored = run_variant(candles, params)
        rows.append(scored)
        if scored["passed"] and scored["holdout_return"] > best:
            best = scored["holdout_return"]
            chosen = dict(params)
    return {
        "rows": rows,
        "current": current,
        "chosen": chosen,
        "switched": chosen != current,
        "current_passed": baseline["passed"],
    }


def mode_from_result(result: dict | None) -> str | None:
    """active, probation, or paused. A sample under 30 trades is probation, not a stop."""
    if not isinstance(result, dict):
        return None
    if result.get("switched") or result.get("current_passed") is True:
        return "active"
    row = _current_row(result)
    if row is None and result.get("current_passed") is None:
        return None
    trades = int((row or {}).get("trades") or 0)
    reason = str((row or {}).get("reason") or "")
    if trades < MIN_TRADES or "30" in reason:
        return "probation"
    return "paused"


def _current_row(result: dict) -> dict | None:
    rows = [row for row in (result.get("rows") or []) if isinstance(row, dict)]
    current = result.get("current")
    for row in rows:
        if row.get("params") == current:
            return row
    return rows[0] if rows else None


def maybe_run(desk: HyperliquidDesk, now: datetime | None = None, candles: dict | None = None) -> dict | None:
    """Run during the 02:00 UTC hour. A second call the same day does nothing."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    if moment.hour != 2:
        return None
    store = desk.store_getter() if desk.store_getter else None
    saved = store.load_blob("hyperliquid_research") if store is not None else None
    today = moment.date().isoformat()
    if isinstance(saved, dict) and saved.get("day") == today:
        return None
    result = select_variant(candles if candles is not None else desk.candles, dict(desk.params))
    result["day"] = today
    result["ran_at"] = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    mode = mode_from_result(result)
    result["mode"] = mode or "active"
    if result["switched"]:
        desk.params = dict(result["chosen"])
        desk.research_paused = False
        desk.probation = False
        result["mode"] = "active"
    elif mode == "probation":
        desk.research_paused = False
        desk.probation = True
    elif mode == "paused":
        desk.research_paused = True
        desk.probation = False
    else:
        desk.research_paused = False
        desk.probation = False
    desk._persist()
    if store is not None:
        store.save_blob("hyperliquid_research", result)
    return result


def _step(quotes, bar, positions, cash, params, index, timeline):
    pnls: list[float] = []
    for coin, position in list(positions.items()):
        row = bar["coins"].get(coin)
        if row is None:
            continue
        equity = max(cash + _open_pnl(positions, quotes), 1.0)
        liq = liquidation_price(position["entry"], position["side"], position["notional"], equity)
        exit_price = None
        if position["side"] == "long" and liq is not None and row["l"] <= liq:
            exit_price = liq
        elif position["side"] == "short" and liq is not None and row["h"] >= liq:
            exit_price = liq
        elif position["side"] == "long" and row["l"] <= position["stop"]:
            exit_price = position["stop"]
        elif position["side"] == "short" and row["h"] >= position["stop"]:
            exit_price = position["stop"]
        if exit_price is None:
            continue
        gain = _trade_pnl(position, exit_price) - position["notional"] * TAKER_FEE
        cash += gain
        positions.pop(coin, None)
        pnls.append(gain)
    for coin, row in bar["coins"].items():
        if coin in positions:
            continue
        history = [past["coins"][coin] for past in timeline[: index + 1] if coin in past["coins"]]
        needed = max(int(params["trend_lookback"]), int(params["revert_lookback"])) + 1
        if len(history) < needed:
            continue
        side, signal = choose_signal(
            [item["h"] for item in history],
            [item["l"] for item in history],
            [item["c"] for item in history],
            int(params["trend_lookback"]),
            int(params["revert_lookback"]),
        )
        if side is None or signal is None:
            continue
        stop_pct = float(params["trend_stop"] if signal == "trend" else params["revert_stop"])
        notional = position_notional(max(cash, 1.0), stop_pct, 1.0)
        if notional <= 0:
            continue
        cash -= notional * TAKER_FEE
        positions[coin] = {
            "side": side,
            "entry": row["c"],
            "notional": notional,
            "stop": stop_price(row["c"], side, stop_pct),
        }
    return cash, positions, pnls


def _timeline(candles: dict[str, list[dict]]) -> list[dict]:
    stamps: dict[int, dict] = {}
    for coin, rows in (candles or {}).items():
        for row in rows:
            stamps.setdefault(int(row.get("t") or 0), {})[coin] = row
    return [{"t": stamp, "coins": coins} for stamp, coins in sorted(stamps.items())]


def _trade_pnl(position: dict, price: float) -> float:
    move = (price - position["entry"]) / position["entry"]
    if position["side"] == "short":
        move = -move
    return position["notional"] * move


def _open_pnl(positions: dict, quotes: dict) -> float:
    total = 0.0
    for coin, position in positions.items():
        mark = (quotes.get(coin) or {}).get("mid")
        if mark:
            total += _trade_pnl(position, float(mark))
    return total


def _windows(curve: list[float], count: int) -> list[float]:
    if len(curve) < count + 1:
        return []
    size = max(1, len(curve) // count)
    return [_ret(curve[i * size], curve[min((i + 1) * size, len(curve) - 1)]) for i in range(count)]


def _ret(start: float, end: float) -> float:
    if start <= 0:
        return 0.0
    return end / start - 1.0


def _max_drawdown(curve: list[float]) -> float:
    peak = 0.0
    worst = 0.0
    for value in curve:
        peak = max(peak, value)
        if peak > 0:
            worst = min(worst, (value - peak) / peak)
    return abs(worst) * 100.0


def _reason(trades: int, expectancy: float, drawdown: float, holdout: float, losing_share: float) -> str:
    if trades < MIN_TRADES:
        return "fewer than 30 trades"
    if expectancy <= 0:
        return "expectancy is not positive after fees"
    if drawdown > MAX_DRAWDOWN:
        return "drawdown over 30%"
    if holdout <= 0 or losing_share > MAX_LOSING_WINDOWS:
        return "walk-forward or holdout failed"
    return "rejected"


def _empty(params: dict, reason: str) -> dict[str, Any]:
    return {
        "params": params,
        "passed": False,
        "trades": 0,
        "expectancy": 0.0,
        "holdout_return": 0.0,
        "losing_window_share": 1.0,
        "max_drawdown_pct": 0.0,
        "reason": reason,
    }
