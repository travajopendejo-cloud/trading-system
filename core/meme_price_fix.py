"""Correct meme fills that used another coin's price, and keep that from happening again.

A ticker is not an identity. STONK and CLAUDIA each name more than one Solana
coin. Marks have to use the mint or the pair stored when the position opened.
A price that moves more than 20x in one tick is ignored, and the same rule
rewrites history that was already booked.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

logger = logging.getLogger(__name__)

MAX_MARK_JUMP = 20.0

_DEX_TOKEN = "https://api.dexscreener.com/latest/dex/tokens/{mint}"
_GECKO_OHLCV = (
    "https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
    "?aggregate=5&before_timestamp={before}&limit=8&currency=usd"
)

QuoteAt = Callable[[str, str, datetime, float], float | None]


def jump_is_impossible(previous: float, price: float, limit: float = MAX_MARK_JUMP) -> bool:
    """True when price is not a usable next mark. Exactly 20x is still allowed."""
    try:
        old = float(previous)
        new = float(price)
    except (TypeError, ValueError):
        return True
    if old <= 0 or new <= 0:
        return True
    ratio = new / old
    return ratio > limit or ratio < (1.0 / limit)


def exit_economics(entry: float, amount: float, market: float, cost_rate: float) -> dict[str, Any]:
    """A paper sell: the market price minus the usual fee and slippage."""
    fill = float(market) * (1.0 - float(cost_rate))
    if fill < 0:
        fill = 0.0
    pnl = (fill - float(entry)) * float(amount)
    return {
        "price": round(fill, 8),
        "notional_usd": round(float(amount) * fill, 2),
        "realized_pnl": round(pnl, 2),
        "pnl_basis": "pair",
    }


def equity_peak_from_history(events: list[dict], initial_equity: float) -> float:
    """The high of realized equity. Opens do not move it. The order is the log's."""
    peak = float(initial_equity)
    for _, equity in realized_equity_points(events, initial_equity):
        if equity > peak:
            peak = equity
    return peak


# Bot rows are that bot's own bankroll. They are not the whole account.
SLICE_SCOPES = {
    "ensemble_trend",
    "swing",
    "hyperliquid",
    "meme_sniper",
    "trend_bot",
    "mean_reversion_bot",
    "breakout_bot",
}


def _moment(value: Any) -> datetime | None:
    return _parse_time(value)


def realized_equity_points(events: list[dict], initial_equity: float) -> list[tuple[datetime | None, float]]:
    """Account equity after each corrected close. The trade log is already corrected."""
    equity = float(initial_equity)
    points: list[tuple[datetime | None, float]] = [(None, equity)]
    ordered = sorted(
        events,
        key=lambda row: (str(row.get("recorded_at") or ""), str(row.get("event_key") or "")),
    )
    for event in ordered:
        if event.get("action") not in ("close", "reduce"):
            continue
        pnl = event.get("realized_pnl")
        if pnl is None:
            continue
        equity += float(pnl)
        points.append((_moment(event.get("recorded_at")), equity))
    return points


def _correction_rows(corrections: list[dict]) -> list[tuple[datetime, float]]:
    """Fake profit removed from each fill, in time order. Positive means the fill was too high."""
    rows: list[tuple[datetime, float]] = []
    for row in corrections or []:
        if not isinstance(row, dict) or not row.get("corrected"):
            continue
        when = _moment(row.get("recorded_at"))
        if when is None:
            continue
        try:
            old = float(row.get("original_pnl") or 0)
            new = float((row.get("corrected") or {}).get("realized_pnl") or 0)
        except (TypeError, ValueError):
            continue
        rows.append((when, old - new))
    rows.sort(key=lambda item: item[0])
    return rows


def fake_pnl_through(corrections: list[dict], when: datetime | None) -> float:
    """Fake profit already inside a mark at `when`. Fills after that moment stay out."""
    if when is None:
        return 0.0
    total = 0.0
    for stamp, fake in _correction_rows(corrections):
        if stamp <= when:
            total += fake
    return total


def fake_pnl_total(corrections: list[dict]) -> float:
    return sum(fake for _, fake in _correction_rows(corrections))


def corrected_account_points(
    events: list[dict],
    initial_equity: float,
    snapshots: list[dict] | None,
    known_levels: list[tuple[str, float]] | None,
    corrections: list[dict] | None,
    current_equity: float | None = None,
) -> list[float]:
    """Every account equity we can prove, with fake meme profit taken out of later points.

    A snapshot from before the bad fills is kept as it was. A later snapshot loses
    only the fake profit that had already been booked by that time. A bot's own
    bankroll is not the account, so those rows are not peaks.
    """
    fixes = list(corrections or [])
    values = [equity for _, equity in realized_equity_points(events, initial_equity)]
    for stamp, level in known_levels or []:
        when = _moment(stamp)
        try:
            number = float(level)
        except (TypeError, ValueError):
            continue
        if number <= 0:
            continue
        values.append(number - fake_pnl_through(fixes, when))
    for row in snapshots or []:
        if not isinstance(row, dict):
            continue
        scope = str(row.get("scope") or "")
        if scope in SLICE_SCOPES:
            continue
        try:
            number = float(row.get("equity") or 0)
        except (TypeError, ValueError):
            continue
        if number <= 0:
            continue
        values.append(number - fake_pnl_through(fixes, _moment(row.get("recorded_at"))))
    if current_equity is not None and float(current_equity) > 0:
        values.append(float(current_equity))
    return values


def peak_is_fake_profit(stored: float, honest: float, fake_total: float) -> bool:
    """True when a stored high is the bogus meme profit sitting on the real book."""
    try:
        stored_peak = float(stored)
        honest_peak = float(honest)
        fake = float(fake_total)
    except (TypeError, ValueError):
        return False
    if stored_peak <= honest_peak + 0.01 or fake <= 1:
        return False
    return (stored_peak - honest_peak) > fake * 0.5


def choose_drawdown_peak(honest: float, stored_peaks: list[float], fake_total: float) -> float:
    """The high-water mark. A real earlier high is kept. A fake meme high is not.

    A correction must not set the peak below the max of the corrected history,
    and it must not throw away a stored peak that the fake profit does not explain.
    """
    base = float(honest)
    chosen = base
    for stored in stored_peaks:
        try:
            number = float(stored)
        except (TypeError, ValueError):
            continue
        if number > chosen and not peak_is_fake_profit(number, base, fake_total):
            chosen = number
    return chosen


def candle_close_at(rows: Any, moment_ts: int, bar_seconds: int = 300) -> float | None:
    """Close of the candle that contains moment_ts. Rows are [time, open, high, low, close, volume]."""
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        try:
            start = int(row[0])
            close = float(row[4])
        except (TypeError, ValueError):
            continue
        if close <= 0:
            continue
        if start <= int(moment_ts) < start + int(bar_seconds):
            return close
    return None


def _parse_time(value: Any) -> datetime | None:
    text = str(value or "")
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _get_json(url: str) -> Any:
    from core.outbound import read_http

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "trading-system", "Accept": "application/json"},
    )
    raw = read_http(request, 15)
    return json.loads(raw.decode() or "null")


def live_historical_mark(mint: str, pair: str, when: datetime, reference: float) -> float | None:
    """Dollar price of this mint's own pool at `when`.

    DexScreener names the pool. GeckoTerminal has the candles. A pool whose
    price is already more than 20x from the last sane mark is not used.
    """
    from meme_sniper.core.parsers import looks_like_mint, sane_quote_pools

    pools: list[str] = []
    if pair:
        pools.append(str(pair))
    if looks_like_mint(mint):
        try:
            payload = _get_json(_DEX_TOKEN.format(mint=mint))
        except Exception as exc:
            logger.info("DexScreener history lookup failed for %s: %s", mint[:6], exc)
            payload = None
        pairs = payload.get("pairs") if isinstance(payload, dict) else None
        for pool in sane_quote_pools(pairs, mint, reference, MAX_MARK_JUMP):
            if pool not in pools:
                pools.append(pool)
    moment_ts = int(when.timestamp())
    before = moment_ts + 300
    for pool in pools[:4]:
        try:
            payload = _get_json(_GECKO_OHLCV.format(pool=pool, before=before))
        except Exception as exc:
            logger.info("Candle lookup failed for pool %s: %s", pool[:6], exc)
            continue
        rows = None
        if isinstance(payload, dict):
            rows = ((payload.get("data") or {}).get("attributes") or {}).get("ohlcv_list")
        close = candle_close_at(rows, moment_ts)
        if close is not None and not jump_is_impossible(reference, close):
            return close
    return None


def _needs_update(event: dict, fix: dict) -> bool:
    if str(event.get("pnl_basis") or "") != str(fix.get("pnl_basis") or ""):
        return True
    if event.get("realized_pnl") is None or fix.get("realized_pnl") is None:
        return True
    return abs(float(event["realized_pnl"]) - float(fix["realized_pnl"])) > 0.009


def _index_identity(risk: dict | None) -> dict[tuple, dict[str, str]]:
    """Mint and pair for each logged fill, taken from the saved sniper book."""
    found: dict[tuple, dict[str, str]] = {}
    if not isinstance(risk, dict):
        return found
    rows = list(risk.get("closed_trades") or []) + list(risk.get("positions") or [])
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        symbol = str(raw.get("symbol") or "")
        mint = str(raw.get("token_address") or "")
        pair = str(raw.get("pair_address") or "")
        key = str(raw.get("key") or "")
        from meme_sniper.core.parsers import looks_like_mint

        if not looks_like_mint(mint) and looks_like_mint(key):
            mint = key
        if not looks_like_mint(mint):
            mint = ""
        amount = raw.get("amount")
        stamp = str(raw.get("closed_at") or raw.get("entry_time") or "")[:16]
        try:
            amount_key = round(float(amount or 0), 4)
        except (TypeError, ValueError):
            amount_key = 0.0
        identity = {"mint": mint, "pair": pair}
        if symbol and stamp and amount_key:
            found[(symbol, stamp, amount_key)] = identity
        if symbol and (mint or pair) and symbol not in found:
            found[(symbol, "", 0.0)] = identity
    return found


def _identity_for(index: dict[tuple, dict[str, str]], event: dict) -> dict[str, str]:
    symbol = str(event.get("symbol") or "")
    stamp = str(event.get("recorded_at") or "")[:16]
    try:
        amount_key = round(float(event.get("amount") or 0), 4)
    except (TypeError, ValueError):
        amount_key = 0.0
    return index.get((symbol, stamp, amount_key)) or index.get((symbol, "", 0.0)) or {"mint": "", "pair": ""}


def _entry_from_book(risk: dict | None, event: dict) -> float | None:
    if not isinstance(risk, dict):
        return None
    symbol = str(event.get("symbol") or "")
    stamp = str(event.get("recorded_at") or "")[:16]
    try:
        amount = float(event.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    for raw in risk.get("closed_trades") or []:
        if not isinstance(raw, dict) or str(raw.get("symbol") or "") != symbol:
            continue
        if str(raw.get("closed_at") or "")[:16] != stamp:
            continue
        try:
            if abs(float(raw.get("amount") or 0) - amount) > 0.01:
                continue
            entry = float(raw.get("entry_price") or 0)
        except (TypeError, ValueError):
            continue
        if entry > 0:
            return entry
    return None


def migrate_meme_prices(store, quote_at: QuoteAt | None = None, cost_rate: float = 0.02) -> int:
    """Rewrite meme exits whose price jumped more than 20x, then fix sniper cash.

    Running it again changes nothing: later sniper cash and daily P&L stay put.
    A missing candle uses the last sane mark.
    The sell still pays cost_rate, which is the scanner's fee plus slippage.
    """
    if quote_at is None:
        quote_at = live_historical_mark
    blob = store.load_blob("meme_price_migration")
    if not isinstance(blob, dict):
        blob = {"version": 1, "events": {}}
    done = blob.setdefault("events", {})
    saved = store.load_blob("meme_sniper")
    risk = saved.get("risk") if isinstance(saved, dict) else None
    index = _index_identity(risk if isinstance(risk, dict) else None)
    books: dict[str, dict[str, float]] = {}
    updated = 0
    changed = False

    ordered = sorted(
        store.trade_events(),
        key=lambda row: (str(row.get("recorded_at") or ""), str(row.get("event_key") or "")),
    )
    for event in ordered:
        if event.get("bot") != "meme_sniper":
            continue
        key = str(event.get("event_key") or "")
        if not key:
            continue
        symbol = str(event.get("symbol") or "")
        book = books.setdefault(symbol, {})
        action = str(event.get("action") or "")
        try:
            price = float(event.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        saved_row = done.get(key)
        if isinstance(saved_row, dict) and saved_row.get("corrected"):
            market = saved_row.get("market")
            if isinstance(market, (int, float)) and float(market) > 0:
                book["sane"] = float(market)
            if book.get("entry") is None and saved_row.get("entry"):
                book["entry"] = float(saved_row["entry"])
            fix = saved_row["corrected"]
            if _needs_update(event, fix):
                store.update_trade_event({**event, **fix})
                updated += 1
            continue
        if isinstance(saved_row, dict) and saved_row.get("skipped"):
            if action == "open" and price > 0:
                book["entry"] = price
                book["sane"] = price
            elif price > 0:
                book["sane"] = price
            continue
        if action == "open":
            if price > 0:
                book["entry"] = price
                book["sane"] = price
            done[key] = {"skipped": True}
            changed = True
            continue
        if action not in ("close", "reduce") or event.get("realized_pnl") is None:
            done[key] = {"skipped": True}
            changed = True
            continue
        reference = book.get("sane") or book.get("entry")
        if not reference:
            reference = _entry_from_book(risk if isinstance(risk, dict) else None, event)
        if not reference or not jump_is_impossible(reference, price):
            if price > 0:
                book["sane"] = price
            if book.get("entry") is None and reference:
                book["entry"] = float(reference)
            done[key] = {"skipped": True}
            changed = True
            continue
        entry = book.get("entry") or reference
        identity = _identity_for(index, event)
        when = _parse_time(event.get("recorded_at"))
        market = None
        if when is not None and (identity.get("mint") or identity.get("pair")):
            try:
                market = quote_at(identity.get("mint") or "", identity.get("pair") or "", when, float(reference))
            except Exception as exc:
                logger.info("Historical price failed for %s: %s", symbol, exc)
                market = None
        try:
            market_value = float(market) if market is not None else 0.0
        except (TypeError, ValueError):
            market_value = 0.0
        if market_value <= 0 or jump_is_impossible(reference, market_value):
            market_value = float(reference)
            source = "last_sane_mark"
        else:
            source = "candle"
        book["sane"] = market_value
        if book.get("entry") is None:
            book["entry"] = float(entry)
        try:
            amount = float(event.get("amount") or 0)
            old_pnl = float(event.get("realized_pnl") or 0)
        except (TypeError, ValueError):
            done[key] = {"skipped": True}
            changed = True
            continue
        fix = exit_economics(float(entry), amount, market_value, cost_rate)
        done[key] = {
            "symbol": symbol,
            "amount": amount,
            "recorded_at": str(event.get("recorded_at") or ""),
            "original_price": price,
            "original_pnl": old_pnl,
            "entry": float(entry),
            "market": market_value,
            "source": source,
            "corrected": fix,
        }
        changed = True
        logger.info(
            "Corrected meme fill %s %s at %s: price %.8f -> %.8f, pnl %.2f -> %.2f (%s)",
            symbol,
            action,
            event.get("recorded_at"),
            price,
            fix["price"],
            old_pnl,
            fix["realized_pnl"],
            source,
        )

    corrections = [row for row in done.values() if isinstance(row, dict) and row.get("corrected")]
    if corrections and isinstance(risk, dict) and "capital_before" not in blob:
        blob["capital_before"] = float(risk.get("capital") or 0)
        blob["daily_before"] = float(risk.get("daily_pnl") or 0)
        blob["daily_reset"] = str(risk.get("daily_reset") or "")
        changed = True
    if changed:
        blob["version"] = 1
        blob["cost_rate"] = float(cost_rate)
        store.save_blob("meme_price_migration", blob)

    events_by_key = {str(event.get("event_key") or ""): event for event in ordered}
    for key, row in done.items():
        if not isinstance(row, dict) or not row.get("corrected"):
            continue
        event = events_by_key.get(key)
        if event is None:
            continue
        if _needs_update(event, row["corrected"]):
            store.update_trade_event({**event, **row["corrected"]})
            updated += 1

    if corrections and isinstance(saved, dict) and isinstance(risk, dict) and "capital_before" in blob:
        # Apply the cash correction once. A later restart must not rewind
        # capital or daily P&L to the post-correction snapshot.
        if not blob.get("capital_applied"):
            # Only the run that actually reprices fills may move cash.
            # Later trades can still mark `changed` when they are recorded as skipped.
            if updated > 0:
                pnl_delta = 0.0
                daily_delta = 0.0
                reset_day = str(blob.get("daily_reset") or "")[:10]
                for row in corrections:
                    fix = row["corrected"]
                    try:
                        delta = float(fix["realized_pnl"]) - float(row.get("original_pnl") or 0)
                    except (TypeError, ValueError):
                        continue
                    pnl_delta += delta
                    if reset_day and str(row.get("recorded_at") or "")[:10] == reset_day:
                        daily_delta += delta
                risk["capital"] = round(float(blob["capital_before"]) + pnl_delta, 2)
                risk["daily_pnl"] = round(float(blob.get("daily_before") or 0) + daily_delta, 2)
            blob["capital_applied"] = True
            changed = True
        _rewrite_closed_trades(risk, done)
        _calm_open_marks(risk)
        saved["risk"] = risk
        store.save_blob("meme_sniper", saved)
    if changed or updated:
        blob["version"] = 1
        blob["cost_rate"] = float(cost_rate)
        blob["note"] = (
            "Meme exits more than 20x from the previous mark were repriced from the entry "
            "mint's own pool. The sell pays the scanner fee and slippage. Cash moves by the same P&L."
        )
        store.save_blob("meme_price_migration", blob)
    return updated


def _rewrite_closed_trades(risk: dict, done: dict) -> None:
    """Keep the saved closes on the same price and P&L as the trade log."""
    trades = risk.get("closed_trades")
    if not isinstance(trades, list):
        return
    pending = [row for row in done.values() if isinstance(row, dict) and row.get("corrected") and row.get("symbol")]
    used: set[int] = set()
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        symbol = str(trade.get("symbol") or "")
        stamp = str(trade.get("closed_at") or "")[:16]
        try:
            amount = float(trade.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        for index, row in enumerate(pending):
            if index in used or str(row.get("symbol") or "") != symbol:
                continue
            if stamp and str(row.get("recorded_at") or "")[:16] not in ("", stamp):
                continue
            try:
                if abs(float(row.get("amount") or 0) - amount) > 0.01:
                    continue
            except (TypeError, ValueError):
                continue
            fix = row["corrected"]
            trade["exit_price"] = float(fix["price"])
            trade["pnl"] = float(fix["realized_pnl"])
            used.add(index)
            break


def _calm_open_marks(risk: dict) -> None:
    """An open position must not keep a 20x peak from a quote we rejected."""
    for pos in risk.get("positions") or []:
        if not isinstance(pos, dict):
            continue
        try:
            entry = float(pos.get("entry_price") or 0)
        except (TypeError, ValueError):
            continue
        if entry <= 0:
            continue
        for field in ("last_mark", "peak_price"):
            try:
                mark = float(pos.get(field) or 0)
            except (TypeError, ValueError):
                mark = 0.0
            if mark > 0 and jump_is_impossible(entry, mark):
                pos[field] = entry
        if not pos.get("last_mark"):
            pos["last_mark"] = entry


def sniper_cash_from_history(events: list[dict], initial_capital: float) -> float:
    """Paper cash after every logged meme buy and sell. Opens spend cash. Exits return it."""
    cash = float(initial_capital)
    ordered = sorted(
        events or [],
        key=lambda row: (str(row.get("recorded_at") or ""), str(row.get("event_key") or "")),
    )
    for event in ordered:
        if event.get("bot") != "meme_sniper":
            continue
        try:
            amount = float(event.get("amount") or 0)
            price = float(event.get("price") or 0)
        except (TypeError, ValueError):
            continue
        action = str(event.get("action") or "")
        if action == "open":
            cash -= amount * price
        elif action in ("close", "reduce"):
            cash += amount * price
    return cash


def sniper_daily_pnl_from_history(events: list[dict], day: str) -> float:
    """Realized meme P&L booked on one UTC day."""
    total = 0.0
    stamp = str(day or "")[:10]
    if not stamp:
        return 0.0
    for event in events or []:
        if event.get("bot") != "meme_sniper":
            continue
        if event.get("action") not in ("close", "reduce"):
            continue
        if event.get("realized_pnl") is None:
            continue
        if str(event.get("recorded_at") or "")[:10] != stamp:
            continue
        total += float(event["realized_pnl"])
    return total


def reconcile_sniper_cash(store, initial_capital: float = 200.0, today: str | None = None) -> bool:
    """Set sniper cash from the full trade history, once.

    A restart used to restore the post-correction balance and drop later exits.
    The trade log is the book of record, so cash is rebuilt from those fills.
    """
    if store is None:
        return False
    saved_basis = store.load_blob("meme_sniper_cash_basis")
    if isinstance(saved_basis, dict) and int(saved_basis.get("version") or 0) >= 1:
        return False
    saved = store.load_blob("meme_sniper")
    if not isinstance(saved, dict) or not isinstance(saved.get("risk"), dict):
        return False
    try:
        events = store.trade_events()
    except Exception:
        return False
    meme_events = [row for row in events if row.get("bot") == "meme_sniper"]
    if not meme_events:
        return False
    if today is None:
        today = datetime.now(timezone.utc).date().isoformat()
    cash = round(sniper_cash_from_history(events, initial_capital), 2)
    daily = round(sniper_daily_pnl_from_history(events, today), 2)
    risk = dict(saved["risk"])
    risk["capital"] = cash
    risk["daily_pnl"] = daily
    risk["daily_reset"] = str(today)[:10]
    saved = dict(saved)
    saved["risk"] = risk
    store.save_blob("meme_sniper", saved)
    store.save_blob(
        "meme_sniper_cash_basis",
        {
            "version": 1,
            "capital": cash,
            "daily_pnl": daily,
            "initial_capital": round(float(initial_capital), 2),
            "day": str(today)[:10],
            "note": (
                "Sniper cash was rebuilt once from every logged meme buy and sell. "
                "Later restarts keep the live book and do not rewind to the price-correction snapshot."
            ),
        },
    )
    return True
