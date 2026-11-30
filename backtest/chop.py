"""Daily chop mean reversion. No leverage.

Buy a coin only when it is below its lower band and the trend is quiet.
Sell at the middle band, after 10 days, or after an 8% loss.
Fee 0.10% and slippage 0.10% per side. Funding-rate carry is not scored:
Binance funding history returned HTTP 451 from this environment.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from backtest.harness import HOLDOUT_END, HOLDOUT_START, _btc_benchmark, _shift_year, _slice_result
from backtest.metrics import evaluate, max_drawdown_pct


@dataclass
class ChopParams:
    band: int = 20
    band_width: float = 2.0
    adx_max: float = 20.0
    max_hold: int = 10
    stop: float = 0.08
    fee: float = 0.001
    slippage: float = 0.001

    @property
    def cost(self) -> float:
        return self.fee + self.slippage


def _adx(high, low, close, length=14):
    n = len(close)
    out = [None] * n
    trs, plus, minus = [], [], []
    for i in range(1, n):
        up = high[i] - high[i - 1]
        down = low[i - 1] - low[i]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
        trs.append(max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1])))
    if len(trs) < length:
        return out
    atr = sum(trs[:length])
    psum = sum(plus[:length])
    msum = sum(minus[:length])
    dxs = []
    for i in range(length, len(trs)):
        atr = atr - atr / length + trs[i]
        psum = psum - psum / length + plus[i]
        msum = msum - msum / length + minus[i]
        if atr <= 0:
            dxs.append(0.0)
            continue
        pdi = 100 * psum / atr
        mdi = 100 * msum / atr
        denom = pdi + mdi
        dxs.append(0.0 if denom == 0 else 100 * abs(pdi - mdi) / denom)
    if len(dxs) < length:
        return out
    smooth = sum(dxs[:length]) / length
    # dxs[0] corresponds to bar index `length` in trs, which is bar length+? 
    # trs[0] is bar 1. dxs[0] is after `length` tr updates, bar index = length.
    # First ADX uses length dx values ending at bar index length + length - 1.
    start = length + length
    if start < n:
        out[start] = smooth
    for j, dx in enumerate(dxs[length:], start=start + 1):
        if j >= n:
            break
        smooth = (smooth * (length - 1) + dx) / length
        out[j] = smooth
    return out


def _bands(close, length, width):
    mid = [None] * len(close)
    lower = [None] * len(close)
    for i in range(length - 1, len(close)):
        window = close[i - length + 1 : i + 1]
        avg = sum(window) / length
        var = sum((value - avg) ** 2 for value in window) / length
        mid[i] = avg
        lower[i] = avg - width * math.sqrt(var)
    return mid, lower


def simulate_chop(coins: dict, params: ChopParams | None = None, initial: float = 10_000.0):
    params = params or ChopParams()
    prepared = {}
    for symbol, frame in coins.items():
        prepared[symbol] = {
            "date": frame["date"],
            "high": frame["high"],
            "low": frame["low"],
            "close": frame["close"],
            "adx": _adx(frame["high"], frame["low"], frame["close"]),
            "bands": _bands(frame["close"], params.band, params.band_width),
        }
    dates = sorted({date for frame in prepared.values() for date in frame["date"]})
    index = {symbol: {date: i for i, date in enumerate(frame["date"])} for symbol, frame in prepared.items()}
    positions = {}
    prev_close = {}
    equity = initial
    curve = []
    daily = []
    trades = []
    for date in dates:
        # Mark yesterday's holdings.
        ret = 0.0
        gross = 0.0
        held = [symbol for symbol, pos in positions.items() if pos["since"] < date]
        weight = (1.0 / max(len(prepared), 1)) if held else 0.0
        for symbol in held:
            pos = positions[symbol]
            i = index[symbol].get(date)
            if i is None:
                continue
            price = prepared[symbol]["close"][i]
            old = prev_close.get(symbol)
            if old:
                ret += weight * (price / old - 1.0)
            gross += weight
        # Exits and entries at the close.
        cost = 0.0
        for symbol, frame in prepared.items():
            i = index[symbol].get(date)
            if i is None:
                continue
            price = frame["close"][i]
            mid, lower = frame["bands"]
            adx = frame["adx"][i]
            pos = positions.get(symbol)
            if pos is not None:
                days = i - pos["i"]
                stop_px = pos["entry"] * (1.0 - params.stop)
                exit_now = price >= (mid[i] or price + 1) or days >= params.max_hold or price <= stop_px
                if exit_now:
                    cost += weight * params.cost
                    trades.append(date)
                    positions.pop(symbol, None)
            elif lower[i] is not None and adx is not None and price < lower[i] and adx < params.adx_max:
                positions[symbol] = {"entry": price, "i": i, "since": date}
                cost += (1.0 / max(len(prepared), 1)) * params.cost
            prev_close[symbol] = price
        ret -= cost
        equity *= 1.0 + ret
        curve.append(equity)
        daily.append(ret)
    return {"dates": dates, "equity": curve, "daily": daily, "trades": trades}


def score_chop(data: dict) -> dict:
    from backtest.data import frame_from_rows

    coins = {}
    for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        frame = frame_from_rows(data[symbol])
        if len(frame["date"]) > 400:
            coins[symbol] = frame
    oos_start = _shift_year(data["BTCUSDT"][0]["date"], 3)
    full = simulate_chop(coins)
    params = ChopParams()

    def window(start, end, name):
        class Wrap:
            pass
        wrapped = Wrap()
        wrapped.dates = full["dates"]
        wrapped.daily_returns = full["daily"]
        dates, daily, equity = _slice_result(wrapped, start, end)
        traded = sum(1 for day in full["trades"] if start <= day <= end)
        row = evaluate(name, daily, equity, traded)
        row["start"] = start
        row["end"] = end
        row["max_drawdown_pct"] = None if not equity else round(max_drawdown_pct(equity) or 0, 2)
        return row

    oos = window(oos_start, "2025-11-19", "Chop mean reversion, 2020-2025")
    hold = window(HOLDOUT_START, HOLDOUT_END, "Chop mean reversion, holdout year")
    btc = _btc_benchmark(data["BTCUSDT"], oos_start, "2025-11-19", params.cost)
    failed = []
    if (oos.get("sharpe") or 0) < 0.8:
        failed.append("Sharpe below 0.8")
    if (oos.get("max_drawdown_pct") or 100) > 30:
        failed.append("max drawdown deeper than 30%")
    if (oos.get("total_return_pct") or 0) <= 0:
        failed.append("lost money")
    return {
        "funding": "Not scored. Binance funding history returned HTTP 451.",
        "oos": oos,
        "holdout": hold,
        "btc_oos_sharpe": btc.get("sharpe"),
        "passed": not failed,
        "failed": failed,
        "rules": "Long only, no leverage. Enter below the lower 20-day band when ADX is under 20. Exit at the middle band, after 10 days, or at an 8% stop.",
    }
