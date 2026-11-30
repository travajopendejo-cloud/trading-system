"""Turn a portfolio weight into a coin amount and a dollar notional.

The trend bot stores a fraction of its own equity, such as -0.175 for a
half-size short. That fraction is not a coin count. Coin amount is
weight times equity divided by price.
"""

from __future__ import annotations


def book_equity(allocated_equity: float, saved_equity: float) -> float:
    """Coin size uses the current allocation. A saved bankroll can be the old book."""
    allocated = float(allocated_equity or 0)
    if allocated > 0:
        return allocated
    return float(saved_equity or 0)


def coin_position(weight: float, equity: float, price: float) -> dict:
    """Signed coin amount and absolute notional for one weight."""
    if price <= 0 or equity <= 0 or abs(weight) < 1e-12:
        return {"amount": 0.0, "notional": 0.0, "weight": float(weight)}
    notional = abs(float(weight)) * float(equity)
    signed = notional / float(price)
    if weight < 0:
        signed = -signed
    return {
        "amount": signed,
        "notional": notional,
        "weight": float(weight),
    }


def within_caps(
    notional: float,
    equity: float,
    per_coin_cap: float,
    *,
    short: bool,
    short_scale: float,
) -> bool:
    """True when the dollar size respects the coin cap, and half size for shorts."""
    if equity <= 0:
        return notional == 0
    cap = abs(float(per_coin_cap)) * float(equity)
    if short:
        cap *= min(1.0, max(0.0, float(short_scale)))
    return float(notional) <= cap + 1e-6


def unrealized_pnl(amount: float, entry_price: float, mark_price: float) -> float:
    """Signed coin amount: a short (negative amount) profits when price falls."""
    if entry_price <= 0 or mark_price <= 0:
        return 0.0
    return float(amount) * (float(mark_price) - float(entry_price))


def blend_entry(previous: float | None, old_weight: float, new_weight: float, fill: float) -> float | None:
    """Average entry when a position grows. A flip or a new position starts at the fill."""
    if abs(new_weight) < 1e-9 or fill <= 0:
        return None
    if previous is None or previous <= 0 or old_weight * new_weight <= 0:
        return float(fill)
    if abs(new_weight) <= abs(old_weight):
        return float(previous)
    added = abs(new_weight) - abs(old_weight)
    return (float(previous) * abs(old_weight) + float(fill) * added) / abs(new_weight)


def entry_from_orders(orders: list[dict], symbol: str) -> float | None:
    """Replay paper fills so an already-open weight keeps its real average price."""
    qty = 0.0
    average = 0.0
    for order in orders:
        if order.get("symbol") != symbol:
            continue
        price = float(order.get("price") or 0)
        usd = float(order.get("usd") or 0)
        if price <= 0 or usd <= 0:
            continue
        change = usd / price
        if order.get("side") == "sell":
            change = -change
        if qty == 0 or qty * change > 0:
            new_qty = qty + change
            if abs(new_qty) < 1e-12:
                qty, average = 0.0, 0.0
            else:
                average = (average * qty + price * change) / new_qty
                qty = new_qty
        elif abs(change) < abs(qty):
            qty += change
        else:
            qty = qty + change
            average = price if abs(qty) > 1e-12 else 0.0
    if abs(qty) < 1e-12 or average <= 0:
        return None
    return float(average)
