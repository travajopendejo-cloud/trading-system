"""A separate $1,000 paper pot that copies one public Hyperliquid stock wallet.

It reads fills from the public info API. It never sends an order and it never
uses a private key. The pot is not part of the main account, so it does not
move that account's equity, peak, or drawdown.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from core.hyperliquid_desk import INFO_URL, post_info

BLOB = "copy_pot"
BUDGET = 1000.0
MAX_LEVERAGE = 5.0
NAME_CAP = 0.20
MAX_DRAWDOWN = 0.30
TAKER_FEE = 0.00045
WALLET = "0xccf135ab352d561a15eb7be2a243cc4fcb7f0ab1"
DEX = "xyz"


def load_copy_config(path: str | Path | None = None) -> dict[str, Any]:
    """Read config/copy_pot.yaml. Missing fields keep the paper defaults."""
    if path is None:
        path = Path(__file__).resolve().parents[1] / "config" / "copy_pot.yaml"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
    except OSError:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    fixed = raw.get("fixed_scale")
    try:
        fixed_scale = None if fixed in (None, "", 0, 0.0) else float(fixed)
    except (TypeError, ValueError):
        fixed_scale = None
    return {
        "wallet": str(raw.get("wallet") or WALLET),
        "dex": str(raw.get("dex") or DEX),
        "pot_usd": float(raw.get("pot_usd") or BUDGET),
        "fixed_scale": fixed_scale,
        "max_leverage": float(raw.get("max_leverage") or MAX_LEVERAGE),
        "name_cap_pct": float(raw.get("name_cap_pct") or NAME_CAP),
        "max_drawdown_pct": float(raw.get("max_drawdown_pct") or MAX_DRAWDOWN),
        "taker_fee": float(raw.get("taker_fee") if raw.get("taker_fee") is not None else TAKER_FEE),
    }


def scale_factor(pot_usd: float, wallet_account_value: float, fixed_scale: float | None) -> float:
    """Pot dollars per wallet dollar. A config scale wins when it is set."""
    if fixed_scale is not None and fixed_scale > 0:
        return float(fixed_scale)
    account = float(wallet_account_value or 0)
    if account <= 0 or pot_usd <= 0:
        return 0.0
    return float(pot_usd) / account


def fill_key(fill: dict) -> str:
    """One id per exchange fill. tid is unique; the hash keeps it readable."""
    tid = fill.get("tid")
    digest = str(fill.get("hash") or "")
    if tid is not None and str(tid) != "":
        return f"{digest}:{tid}"
    return digest


def coin_name(coin: str) -> str:
    text = str(coin or "")
    if ":" in text:
        return text.split(":", 1)[1] or text
    return text


def is_stock_perp(coin: str) -> bool:
    """Builder dex names look like xyz:NVDA. Plain crypto coins are not copied."""
    return ":" in str(coin or "")


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def signed_delta(side: str, size: float) -> float:
    """Hyperliquid B is a buy, A is a sell. Size is a positive coin count."""
    if size <= 0:
        return 0.0
    return size if str(side or "").upper() == "B" else -size


def split_close_and_open(qty: float, delta: float) -> tuple[float, float]:
    """Split one fill into the part that reduces risk and the part that adds it."""
    if abs(delta) < 1e-12:
        return 0.0, 0.0
    if abs(qty) < 1e-12 or (qty > 0) == (delta > 0):
        return 0.0, delta
    close_mag = min(abs(qty), abs(delta))
    close_delta = close_mag if delta > 0 else -close_mag
    open_mag = abs(delta) - close_mag
    if open_mag < 1e-12:
        return close_delta, 0.0
    open_delta = open_mag if delta > 0 else -open_mag
    return close_delta, open_delta


def apply_position(qty: float, entry: float, delta: float, price: float) -> tuple[float, float, float]:
    """Return new qty, new entry, and gross realized P&L. Fees are separate."""
    if abs(delta) < 1e-12 or price <= 0:
        return qty, entry, 0.0
    if abs(qty) < 1e-12 or (qty > 0) == (delta > 0):
        new_qty = qty + delta
        if abs(new_qty) < 1e-12:
            return 0.0, 0.0, 0.0
        new_entry = (abs(qty) * entry + abs(delta) * price) / abs(new_qty)
        return new_qty, new_entry, 0.0
    close_mag = min(abs(qty), abs(delta))
    if qty > 0:
        realized = (price - entry) * close_mag
    else:
        realized = (entry - price) * close_mag
    leftover = abs(qty) - close_mag
    opened = abs(delta) - close_mag
    if leftover > 1e-12:
        return (leftover if qty > 0 else -leftover), entry, realized
    if opened > 1e-12:
        return (opened if delta > 0 else -opened), price, realized
    return 0.0, 0.0, realized


class CopyPot:
    """Paper ledger for copied stock-perp fills. Network is only used in tick."""

    def __init__(self, store_getter: Callable[[], Any], config: dict[str, Any] | None = None, fetch: Callable | None = None) -> None:
        self._store = store_getter
        self.config = config or load_copy_config()
        self.fetch = fetch or fetch_public
        self.budget = float(self.config["pot_usd"])
        self.realized = 0.0
        self.fees = 0.0
        self.peak = self.budget
        self.positions: dict[str, dict[str, float]] = {}
        self.fills: list[dict[str, Any]] = []
        self.seen: list[str] = []
        self._seen: set[str] = set()
        self.marks: dict[str, float] = {}
        self.started_at_ms: int | None = None
        self.wallet_account_value: float | None = None
        self.scale: float | None = None
        self.last_error: str | None = None
        self._loaded = False

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        store = self._store()
        saved = store.load_blob(BLOB) if store is not None else None
        if not isinstance(saved, dict):
            return
        self.realized = _num(saved.get("realized"))
        self.fees = _num(saved.get("fees"))
        self.peak = _num(saved.get("peak")) or self.budget
        self.started_at_ms = None if saved.get("started_at_ms") in (None, "") else int(saved["started_at_ms"])
        self.wallet_account_value = None if saved.get("wallet_account_value") in (None, "") else _num(saved.get("wallet_account_value"))
        self.scale = None if saved.get("scale") in (None, "") else _num(saved.get("scale"))
        self.marks = {str(key): _num(value) for key, value in (saved.get("marks") or {}).items()}
        self.positions = {}
        for coin, row in (saved.get("positions") or {}).items():
            if not isinstance(row, dict):
                continue
            self.positions[str(coin)] = {"qty": _num(row.get("qty")), "entry": _num(row.get("entry"))}
        self.fills = [row for row in (saved.get("fills") or []) if isinstance(row, dict)]
        self.seen = [str(key) for key in (saved.get("seen") or [])]
        self._seen = set(self.seen)

    def save(self) -> None:
        store = self._store()
        if store is None:
            return
        store.save_blob(
            BLOB,
            {
                "paper": True,
                "realized": self.realized,
                "fees": self.fees,
                "peak": self.peak,
                "started_at_ms": self.started_at_ms,
                "wallet_account_value": self.wallet_account_value,
                "scale": self.scale,
                "marks": self.marks,
                "positions": self.positions,
                "fills": self.fills,
                "seen": self.seen[-4000:],
            },
        )

    def equity(self) -> float:
        """Starting cash plus gross realized P&L, minus fees, plus the open mark."""
        return self.budget + self.realized - self.fees + self.unrealized()

    def unrealized(self) -> float:
        total = 0.0
        for coin, pos in self.positions.items():
            mark = self.marks.get(coin) or pos["entry"]
            total += pos["qty"] * (mark - pos["entry"])
        return total

    def drawdown_pct(self) -> float:
        if self.peak <= 0:
            return 0.0
        return max(0.0, (self.peak - self.equity()) / self.peak * 100.0)

    def brake_on(self) -> bool:
        if self.peak <= 0:
            return False
        return (self.peak - self.equity()) / self.peak >= float(self.config["max_drawdown_pct"])

    def _touch_peak(self) -> None:
        current = self.equity()
        if current > self.peak:
            self.peak = current

    def _gross(self, skip: str | None = None) -> float:
        total = 0.0
        for coin, pos in self.positions.items():
            if coin == skip:
                continue
            mark = self.marks.get(coin) or pos["entry"]
            total += abs(pos["qty"]) * mark
        return total

    def _clip_open(self, coin: str, delta: float, price: float) -> float:
        """Shrink a risk-adding fill so one name and the whole pot stay inside the caps."""
        if abs(delta) < 1e-12 or price <= 0:
            return 0.0
        if self.brake_on():
            return 0.0
        equity = self.equity()
        if equity <= 0:
            return 0.0
        current = self.positions.get(coin) or {"qty": 0.0, "entry": price}
        name_now = abs(current["qty"]) * price
        name_room = float(self.config["name_cap_pct"]) * equity - name_now
        lev_room = float(self.config["max_leverage"]) * equity - self._gross()
        room = min(name_room, lev_room)
        if room <= 0.01:
            return 0.0
        wanted = abs(delta) * price
        allowed = min(wanted, room)
        signed = allowed / price
        return signed if delta > 0 else -signed

    def ingest_fill(self, fill: dict, scale: float) -> bool:
        """Copy one wallet fill. A repeated hash/tid is ignored. Returns True if it was new."""
        key = fill_key(fill)
        if not key or key in self._seen:
            return False
        coin = str(fill.get("coin") or "")
        if not is_stock_perp(coin):
            self._remember(key)
            return False
        when = fill.get("time")
        if self.started_at_ms is not None and when is not None and int(when) < int(self.started_at_ms):
            self._remember(key)
            return False
        price = _num(fill.get("px"))
        size = abs(_num(fill.get("sz"))) * float(scale)
        if price <= 0 or size <= 0:
            self._remember(key)
            return False
        delta = signed_delta(str(fill.get("side") or ""), size)
        current = self.positions.get(coin) or {"qty": 0.0, "entry": price}
        close_delta, open_delta = split_close_and_open(current["qty"], delta)
        qty, entry = current["qty"], current["entry"]
        realized = 0.0
        executed = 0.0
        if abs(close_delta) > 1e-12:
            qty, entry, gained = apply_position(qty, entry, close_delta, price)
            realized += gained
            executed += close_delta
            if abs(qty) < 1e-10:
                self.positions.pop(coin, None)
            else:
                self.positions[coin] = {"qty": qty, "entry": entry}
        open_delta = self._clip_open(coin, open_delta, price)
        if abs(open_delta) > 1e-12:
            held = self.positions.get(coin) or {"qty": 0.0, "entry": price}
            qty, entry, gained = apply_position(held["qty"], held["entry"], open_delta, price)
            realized += gained
            executed += open_delta
            self.positions[coin] = {"qty": qty, "entry": entry}
        if abs(executed) < 1e-12:
            self._remember(key)
            return False
        fee = abs(executed) * price * float(self.config["taker_fee"])
        self.realized += realized
        self.fees += fee
        self.marks[coin] = price
        self.fills.append(
            {
                "key": key,
                "coin": coin,
                "symbol": coin_name(coin),
                "side": "buy" if executed > 0 else "sell",
                "qty": abs(executed),
                "price": price,
                "fee": fee,
                "realized": realized,
                "time": when,
            }
        )
        self._remember(key)
        self._touch_peak()
        return True

    def _remember(self, key: str) -> None:
        if key in self._seen:
            return
        self._seen.add(key)
        self.seen.append(key)
        if len(self.seen) > 4000:
            self.seen = self.seen[-4000:]
            self._seen = set(self.seen)

    def ingest(self, fills: list[dict], wallet_account_value: float, marks: dict[str, float] | None = None) -> int:
        """Copy a batch. Scale is pot size divided by the wallet's stock-dex account value."""
        self.load()
        self.wallet_account_value = float(wallet_account_value or 0)
        factor = scale_factor(self.budget, self.wallet_account_value, self.config.get("fixed_scale"))
        self.scale = factor
        copied = 0
        ordered = sorted(fills or [], key=lambda row: int(row.get("time") or 0))
        for fill in ordered:
            if self.ingest_fill(fill, factor):
                copied += 1
        if marks:
            for coin, price in marks.items():
                number = _num(price)
                if number > 0:
                    self.marks[str(coin)] = number
        self._touch_peak()
        return copied

    def tick(self, now_ms: int | None = None) -> None:
        """One poll on the public info API. The first poll only stamps the start."""
        self.load()
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        if self.started_at_ms is None:
            self.started_at_ms = now
            self.peak = max(self.peak, self.budget)
            self.save()
            return
        try:
            account, marks, fills = self.fetch(self.config["wallet"], self.config["dex"], int(self.started_at_ms))
        except Exception as exc:
            self.last_error = str(exc)
            self.save()
            return
        self.last_error = None
        self.ingest(fills, account, marks)
        self.save()

    def status(self) -> dict[str, Any]:
        """The small card. Ten fills, not the whole ledger."""
        self.load()
        equity = self.equity()
        positions = []
        for coin, pos in self.positions.items():
            mark = self.marks.get(coin) or pos["entry"]
            positions.append(
                {
                    "symbol": coin_name(coin),
                    "coin": coin,
                    "side": "long" if pos["qty"] > 0 else "short",
                    "qty": pos["qty"],
                    "entry": pos["entry"],
                    "mark": mark,
                    "notional": abs(pos["qty"]) * mark,
                    "pnl": pos["qty"] * (mark - pos["entry"]),
                }
            )
        recent = self.fills[-10:]
        return {
            "label": "Copy pot",
            "paper": True,
            "budget": round(self.budget, 2),
            "equity": round(equity, 2),
            "pnl": round(equity - self.budget, 2),
            "realized_pnl": round(self.realized, 2),
            "unrealized_pnl": round(self.unrealized(), 2),
            "fees": round(self.fees, 2),
            "peak": round(self.peak, 2),
            "drawdown_pct": round(self.drawdown_pct(), 2),
            "halted": self.brake_on(),
            "scale": None if self.scale is None else round(self.scale, 8),
            "wallet_account_value": None if self.wallet_account_value is None else round(self.wallet_account_value, 2),
            "open_positions": positions,
            "recent_fills": [
                {
                    "symbol": row.get("symbol"),
                    "side": row.get("side"),
                    "qty": row.get("qty"),
                    "price": row.get("price"),
                    "time": row.get("time"),
                }
                for row in recent
            ],
            "started_at": None if self.started_at_ms is None else datetime.fromtimestamp(self.started_at_ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "note": "Paper only. This pot does not change the main account, its peak, or its drawdown.",
        }

    def full_state(self) -> dict[str, Any]:
        """Every copied fill. The status card does not include this list."""
        card = self.status()
        card["fills"] = list(self.fills)
        return card


def fetch_public(wallet: str, dex: str, start_ms: int) -> tuple[float, dict[str, float], list[dict]]:
    """Account value, mids, and fills since the pot started. No private key."""
    state = post_info({"type": "clearinghouseState", "user": wallet, "dex": dex}, timeout=12)
    account = 0.0
    if isinstance(state, dict):
        account = _num((state.get("marginSummary") or {}).get("accountValue"))
    mids_payload = post_info({"type": "allMids", "dex": dex}, timeout=12)
    marks: dict[str, float] = {}
    if isinstance(mids_payload, dict):
        for coin, price in mids_payload.items():
            number = _num(price)
            if number > 0:
                marks[str(coin)] = number
    fills: list[dict] = []
    cursor = int(start_ms)
    for _ in range(3):
        batch = post_info(
            {"type": "userFillsByTime", "user": wallet, "startTime": cursor},
            timeout=12,
        )
        if not isinstance(batch, list) or not batch:
            break
        fills.extend(row for row in batch if isinstance(row, dict))
        if len(batch) < 2000:
            break
        newest = max(int(row.get("time") or 0) for row in batch)
        if newest < cursor:
            break
        cursor = newest + 1
    return account, marks, fills


# Imported for tests that want the URL without calling it.
PUBLIC_INFO_URL = INFO_URL
