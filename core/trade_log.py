"""Paper fill log. This records what already happened. It does not decide trades."""

from __future__ import annotations

from datetime import datetime, timezone

# A resize smaller than this fraction of the coin amount is bookkeeping, not a fill worth showing.
RESIZE_FRACTION = 0.01


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _coins(weight: float, equity: float, price: float) -> float:
    if price <= 0 or equity <= 0 or abs(weight) < 1e-12:
        return 0.0
    return abs(float(weight)) * float(equity) / float(price)


def _side(weight: float) -> str | None:
    if weight > 1e-12:
        return "long"
    if weight < -1e-12:
        return "short"
    return None


def fill_reason(old_weight: float, new_weight: float, scale: float = 1.0, stopped: bool = False) -> str:
    flat = abs(new_weight) < 1e-12
    if stopped or (scale <= 0 and flat and abs(old_weight) >= 1e-12):
        return "stop-out"
    if scale < 0.999:
        return "risk guard scale"
    if old_weight * new_weight < 0:
        return "signal flip"
    return "rebalance"


def _event(
    *,
    bot: str,
    symbol: str,
    side: str,
    action: str,
    amount: float,
    price: float,
    reason: str,
    decision_date: str,
    realized_pnl: float | None,
    backfilled: bool = False,
    event_key: str | None = None,
    recorded_at: str | None = None,
) -> dict:
    stamp = recorded_at or _stamp(decision_date)
    key = event_key or "|".join([bot, decision_date or stamp, symbol, action, side])
    notional = abs(float(amount)) * float(price) if price else 0.0
    return {
        "event_key": key,
        "recorded_at": stamp,
        "bot": bot,
        "symbol": symbol,
        "side": side,
        "action": action,
        "amount": round(abs(float(amount)), 8),
        "price": round(float(price), 8),
        "notional_usd": round(notional, 2),
        "realized_pnl": None if realized_pnl is None else round(float(realized_pnl), 2),
        "reason": reason,
        "backfilled": bool(backfilled),
    }


def _stamp(decision_date: str | None) -> str:
    text = (decision_date or "").strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text + "T00:00:00Z"
    return _now()


def _pnl(side: str, entry: float | None, price: float, coins: float) -> float | None:
    if entry is None or entry <= 0 or coins <= 0 or price <= 0:
        return None
    if side == "short":
        return (float(entry) - float(price)) * float(coins)
    return (float(price) - float(entry)) * float(coins)


def events_for_weight_change(
    *,
    bot: str,
    symbol: str,
    old_weight: float,
    new_weight: float,
    equity: float,
    price: float,
    entry_price: float | None,
    reason: str,
    decision_date: str,
) -> list[dict]:
    """One fill, as log rows. Tiny resizes return nothing. Opens and closes always return a row."""
    if price <= 0:
        return []
    old_side = _side(old_weight)
    new_side = _side(new_weight)
    old_amount = _coins(old_weight, equity, price)
    new_amount = _coins(new_weight, equity, price)
    if old_side and new_side and old_side != new_side:
        closing = _event(
            bot=bot,
            symbol=symbol,
            side=old_side,
            action="close",
            amount=old_amount,
            price=price,
            reason="signal flip",
            decision_date=decision_date,
            realized_pnl=_pnl(old_side, entry_price, price, old_amount),
        )
        opening = _event(
            bot=bot,
            symbol=symbol,
            side=new_side,
            action="open",
            amount=new_amount,
            price=price,
            reason="signal flip",
            decision_date=decision_date,
            realized_pnl=None,
        )
        return [closing, opening]
    if old_side is None and new_side:
        return [
            _event(
                bot=bot,
                symbol=symbol,
                side=new_side,
                action="open",
                amount=new_amount,
                price=price,
                reason=reason,
                decision_date=decision_date,
                realized_pnl=None,
            )
        ]
    if new_side is None and old_side:
        return [
            _event(
                bot=bot,
                symbol=symbol,
                side=old_side,
                action="close",
                amount=old_amount,
                price=price,
                reason=reason,
                decision_date=decision_date,
                realized_pnl=_pnl(old_side, entry_price, price, old_amount),
            )
        ]
    if old_side is None or new_side is None:
        return []
    base = max(old_amount, new_amount)
    if base <= 0 or abs(new_amount - old_amount) < base * RESIZE_FRACTION:
        return []
    if new_amount > old_amount:
        return [
            _event(
                bot=bot,
                symbol=symbol,
                side=new_side,
                action="increase",
                amount=new_amount - old_amount,
                price=price,
                reason=reason,
                decision_date=decision_date,
                realized_pnl=None,
            )
        ]
    closed = old_amount - new_amount
    return [
        _event(
            bot=bot,
            symbol=symbol,
            side=old_side,
            action="reduce",
            amount=closed,
            price=price,
            reason=reason,
            decision_date=decision_date,
            realized_pnl=_pnl(old_side, entry_price, price, closed),
        )
    ]


def net_logged_amount(events: list[dict], bot: str, symbol: str, side: str) -> float:
    """Coins still open in the log: opens and adds, minus reduces and closes."""
    total = 0.0
    for event in events:
        if event.get("bot") != bot or event.get("symbol") != symbol or event.get("side") != side:
            continue
        amount = abs(float(event.get("amount") or 0))
        action = event.get("action")
        if action in ("open", "increase"):
            total += amount
        elif action in ("reduce", "close"):
            total -= amount
    return total


def later_resize_date(orders: list[dict] | None, symbol: str, events: list[dict], bot: str, side: str) -> str | None:
    """A fill date after the first log line, when one exists."""
    first = None
    for event in events:
        if event.get("bot") != bot or event.get("symbol") != symbol or event.get("side") != side:
            continue
        day = str(event.get("recorded_at") or "")[:10]
        if len(day) == 10 and day[4] == "-" and (first is None or day < first):
            first = day
    latest = None
    for order in orders or []:
        if order.get("symbol") != symbol:
            continue
        day = str(order.get("date") or "")
        if len(day) != 10 or day[4] != "-":
            continue
        if first is not None and day <= first:
            continue
        if latest is None or day > latest:
            latest = day
    return latest


def reconcile_size_event(position: dict, events: list[dict]) -> dict | None:
    """One increase or reduce when the log's coins do not match the open position.

    The key is the target size, so writing the same gap again is a no-op.
    A position with no log line is left for the open backfill.
    """
    bot = str(position.get("bot") or "")
    symbol = str(position.get("symbol") or "")
    side = str(position.get("side") or "long")
    target = float(position.get("amount") or 0)
    price = float(position.get("entry_price") or position.get("mark_price") or 0)
    if not bot or not symbol or target <= 0 or price <= 0:
        return None
    net = net_logged_amount(events, bot, symbol, side)
    if abs(net) <= 1e-12:
        return None
    diff = target - net
    base = max(target, abs(net))
    if abs(diff) < base * RESIZE_FRACTION:
        return None
    known = position.get("resized_at")
    return _event(
        bot=bot,
        symbol=symbol,
        side=side,
        action="increase" if diff > 0 else "reduce",
        amount=abs(diff),
        price=price,
        reason="rebalance" if known else "backfill",
        decision_date=str(known or ""),
        realized_pnl=None,
        backfilled=not bool(known),
        event_key=f"reconcile|{bot}|{symbol}|{side}|{target:.8f}",
        recorded_at=_stamp(str(known)) if known else None,
    )


def backfill_open_event(
    *,
    bot: str,
    symbol: str,
    side: str,
    amount: float,
    entry_price: float | None,
    opened_at: str | None,
) -> dict | None:
    """One open row for a position that has no log line yet."""
    if not symbol or amount is None or float(amount) <= 0 or not entry_price or float(entry_price) <= 0:
        return None
    known = bool(opened_at)
    stamp = _stamp(opened_at) if known else _now()
    if known and "T" in str(opened_at):
        stamp = str(opened_at).replace("+00:00", "Z")
        if stamp.endswith("+0000"):
            stamp = stamp[:-5] + "Z"
    return _event(
        bot=bot,
        symbol=symbol,
        side=side or "long",
        action="open",
        amount=float(amount),
        price=float(entry_price),
        reason="" if known else "backfill",
        decision_date=stamp,
        realized_pnl=None,
        backfilled=not known,
        event_key=f"open|{bot}|{symbol}|{side or 'long'}|{round(float(entry_price), 8)}",
        recorded_at=stamp,
    )


def _coin_name(symbol: str) -> str:
    text = symbol or ""
    if text.endswith("USDT") and len(text) > 4:
        return text[:-4]
    return text


def _amount_text(amount: float) -> str:
    text = f"{float(amount):.4f}"
    if abs(float(amount)) >= 1:
        text = text.rstrip("0").rstrip(".")
    return text


def _price_text(price: float) -> str:
    value = float(price)
    if value >= 100 and abs(value - round(value)) < 0.001:
        return f"${value:,.0f}"
    if value >= 100:
        return f"${value:,.2f}"
    if value >= 1:
        return f"${value:,.2f}"
    return f"${value:,.4f}"


def _notional_text(notional: float) -> str:
    value = float(notional)
    if abs(value - round(value)) < 0.005:
        return f"${value:,.0f}"
    return f"${value:,.2f}"


def describe_event(event: dict) -> str:
    """One plain-English line, such as 'Opened short BTC 0.0273 @ $61,550 ($1,680)'."""
    verbs = {"open": "Opened", "increase": "Added to", "reduce": "Reduced", "close": "Closed"}
    verb = verbs.get(event.get("action") or "", "Updated")
    sentence = (
        f"{verb} {event.get('side') or 'long'} {_coin_name(str(event.get('symbol') or ''))} "
        f"{_amount_text(float(event.get('amount') or 0))} @ {_price_text(float(event.get('price') or 0))} "
        f"({_notional_text(float(event.get('notional_usd') or 0))})"
    )
    pnl = event.get("realized_pnl")
    if pnl is not None and event.get("action") in ("reduce", "close"):
        sentence += f", realized ${float(pnl):,.2f}"
    reason = (event.get("reason") or "").strip()
    if reason:
        sentence += f" — {reason}"
    return sentence


def with_summary(event: dict) -> dict:
    row = dict(event)
    row["summary"] = describe_event(row)
    return row
