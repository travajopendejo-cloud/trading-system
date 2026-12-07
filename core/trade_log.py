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
    best_price: float | None = None,
    floor_price: float | None = None,
) -> dict:
    stamp = recorded_at or _stamp(decision_date)
    key = event_key or "|".join([bot, decision_date or stamp, symbol, action, side])
    notional = abs(float(amount)) * float(price) if price else 0.0
    row = {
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
        # New rows are sized at the entry. The migration skips them.
        "pnl_basis": "entry",
    }
    if best_price is not None and float(best_price) > 0:
        row["best_price"] = round(float(best_price), 8)
    if floor_price is not None and float(floor_price) > 0:
        row["floor_price"] = round(float(floor_price), 8)
    return row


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


def _held_coins(weight: float, equity: float, entry: float | None, fill: float) -> float:
    """Coins already on the book. They were sized at the entry, not at the exit."""
    basis = float(entry) if entry and float(entry) > 0 else float(fill)
    return _coins(weight, equity, basis)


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
    recorded_at: str | None = None,
    best_price: float | None = None,
    floor_price: float | None = None,
) -> list[dict]:
    """One fill, as log rows. Tiny resizes return nothing. Opens and closes always return a row.

    Coins that leave the book are sized at the entry price. Sizing them at the
    exit price overstated shorts after the price had fallen.
    """
    if price <= 0:
        return []
    old_side = _side(old_weight)
    new_side = _side(new_weight)
    old_amount = _held_coins(old_weight, equity, entry_price, price)
    stamp = recorded_at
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
            recorded_at=stamp,
            best_price=best_price,
            floor_price=floor_price,
        )
        opening = _event(
            bot=bot,
            symbol=symbol,
            side=new_side,
            action="open",
            amount=_coins(new_weight, equity, price),
            price=price,
            reason="signal flip",
            decision_date=decision_date,
            realized_pnl=None,
            recorded_at=stamp,
        )
        return [closing, opening]
    if old_side is None and new_side:
        return [
            _event(
                bot=bot,
                symbol=symbol,
                side=new_side,
                action="open",
                amount=_coins(new_weight, equity, price),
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
                recorded_at=stamp,
                best_price=best_price,
                floor_price=floor_price,
            )
        ]
    if old_side is None or new_side is None:
        return []
    # The 1% band is a fraction of the weight. Comparing coins at two prices
    # would turn a small add into a reduce after a big move.
    base = max(abs(old_weight), abs(new_weight))
    if base <= 0 or abs(abs(new_weight) - abs(old_weight)) < base * RESIZE_FRACTION:
        return []
    if abs(new_weight) > abs(old_weight):
        added = _coins(abs(new_weight) - abs(old_weight), equity, price)
        return [
            _event(
                bot=bot,
                symbol=symbol,
                side=new_side,
                action="increase",
                amount=added,
                price=price,
                reason=reason,
                decision_date=decision_date,
                realized_pnl=None,
                recorded_at=stamp,
            )
        ]
    closed = _held_coins(abs(old_weight) - abs(new_weight), equity, entry_price, price)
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
            recorded_at=stamp,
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
    best = event.get("best_price")
    floor = event.get("floor_price")
    if best:
        sentence += f", best {_price_text(float(best))}"
    if floor:
        sentence += f", floor {_price_text(float(floor))}"
    reason = (event.get("reason") or "").strip()
    if reason:
        sentence += f" — {reason}"
    return sentence


def corrected_close_event(event: dict, cost_rate: float) -> dict | None:
    """Resize one stored close that used the exit price as the coin count.

    Profit-lock rows also pick up the standard exit cost. A rebalance reduce
    already paid that cost in its fill, so only the coin count changes.
    Returns None when the row is already on an entry basis or has no P&L to fix.
    A dict with only pnl_basis means the coins were already right.
    """
    if str(event.get("pnl_basis") or "") == "entry":
        return None
    if event.get("bot") != "ensemble_trend":
        return None
    if event.get("action") not in ("close", "reduce"):
        return None
    pnl = event.get("realized_pnl")
    if pnl is None:
        return None
    amount = float(event.get("amount") or 0)
    price = float(event.get("price") or 0)
    notional = float(event.get("notional_usd") or 0)
    if amount <= 0 or price <= 0:
        return None
    side = str(event.get("side") or "")
    if side == "short":
        entry = price + float(pnl) / amount
    elif side == "long":
        entry = price - float(pnl) / amount
    else:
        return None
    if entry <= 0:
        return None
    if notional <= 0:
        notional = amount * price
    # The bug stored coins = notional / exit, so notional and amount * price match.
    if abs(notional - amount * price) / notional > 0.05:
        return {"pnl_basis": "entry"}
    correct_amount = notional / entry
    if abs(correct_amount - amount) / amount < 0.001:
        return {"pnl_basis": "entry"}
    fill = price
    if (event.get("reason") or "") == "profit_lock" and cost_rate and cost_rate > 0:
        fill = price * (1.0 + float(cost_rate)) if side == "short" else price * (1.0 - float(cost_rate))
    if side == "short":
        correct_pnl = (entry - fill) * correct_amount
    else:
        correct_pnl = (fill - entry) * correct_amount
    return {
        "amount": round(correct_amount, 8),
        "price": round(fill, 8),
        "notional_usd": round(correct_amount * fill, 2),
        "realized_pnl": round(correct_pnl, 2),
        "pnl_basis": "entry",
    }


def migrate_realized_pnl(store, cost_rate: float) -> int:
    """Correct stored ensemble closes once. Running it again changes nothing."""
    blob = store.load_blob("realized_pnl_migration")
    if not isinstance(blob, dict):
        blob = {"version": 1, "events": {}}
    done = blob.setdefault("events", {})
    changed = False
    updated = 0
    for event in store.trade_events():
        if event.get("bot") != "ensemble_trend":
            continue
        if event.get("action") not in ("close", "reduce"):
            continue
        if event.get("realized_pnl") is None:
            continue
        key = str(event.get("event_key") or "")
        if not key:
            continue
        saved = done.get(key)
        if isinstance(saved, dict) and saved.get("corrected"):
            fix = saved["corrected"]
            if _event_needs_fix(event, fix):
                store.update_trade_event({**event, **fix})
                updated += 1
            continue
        if isinstance(saved, dict) and saved.get("skipped"):
            continue
        if str(event.get("pnl_basis") or "") == "entry":
            done[key] = {"skipped": True}
            changed = True
            continue
        fix = corrected_close_event(event, cost_rate)
        if not fix:
            done[key] = {"skipped": True}
            changed = True
            continue
        done[key] = {"original_pnl": event.get("realized_pnl"), "corrected": fix}
        store.update_trade_event({**event, **fix})
        updated += 1
        changed = True
    if changed or updated:
        blob["version"] = 1
        blob["cost_rate"] = float(cost_rate)
        blob["note"] = (
            "Ensemble closes were resized at the entry. "
            "Profit-lock exits also pay fee_rate + slippage_rate. Rebalance reduces already included that cost."
        )
        store.save_blob("realized_pnl_migration", blob)
    return updated


def _event_needs_fix(event: dict, fix: dict) -> bool:
    if str(event.get("pnl_basis") or "") != "entry":
        return True
    if fix.get("realized_pnl") is None or event.get("realized_pnl") is None:
        return False
    return abs(float(event["realized_pnl"]) - float(fix["realized_pnl"])) > 0.009


def with_summary(event: dict) -> dict:
    row = dict(event)
    row["summary"] = describe_event(row)
    return row
