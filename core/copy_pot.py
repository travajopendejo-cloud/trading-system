"""Separate $1,000 paper pots that copy public Hyperliquid wallets.

Each pot has its own ledger. None of them is part of the main account, so a
copy fill does not move that account's equity, peak, or drawdown. The code
reads the public info API. It never sends an order and it never uses a key.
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
STOCK_WALLET = "0xccf135ab352d561a15eb7be2a243cc4fcb7f0ab1"
CRYPTO_A_WALLET = "0xb45f5c538dd6573cae750d29b22117e45e0f9a6d"
CRYPTO_B_WALLET = "0x8fc7c0442e582bca195978c5a4fdec2e7c5bb0f7"
DEX = "xyz"
RECENT_FILLS = 5


def _defaults(pot_id: str, label: str, wallet: str, dex: str, market: str, blob: str | None = None) -> dict[str, Any]:
    return {
        "id": pot_id,
        "label": label,
        "wallet": wallet,
        "dex": dex,
        "market": market,
        "blob": blob or _blob_name(pot_id, market),
        "pot_usd": BUDGET,
        "fixed_scale": None,
        "max_leverage": MAX_LEVERAGE,
        "name_cap_pct": NAME_CAP,
        "max_drawdown_pct": MAX_DRAWDOWN,
        "taker_fee": TAKER_FEE,
    }


def builtin_pots() -> list[dict[str, Any]]:
    """The stock pot plus two crypto pots. Used when the config file is missing."""
    return [
        _defaults("stocks", "Stock copy pot", STOCK_WALLET, DEX, "stock", BLOB),
        _defaults("crypto-a", "Crypto pot A", CRYPTO_A_WALLET, "", "crypto"),
        _defaults("crypto-b", "Crypto pot B", CRYPTO_B_WALLET, "", "crypto"),
    ]


def _blob_name(pot_id: str, market: str) -> str:
    """The stock pot keeps the original blob so its ledger is not rewritten."""
    if pot_id in ("", "stocks", "copy_pot") or (market == "stock" and pot_id in ("", "stocks")):
        return BLOB
    safe = "".join(ch for ch in pot_id.lower() if ch.isalnum() or ch in ("-", "_"))
    return f"copy_pot_{safe or 'pot'}"


def _fixed_scale(value: Any) -> float | None:
    try:
        if value in (None, "", 0, 0.0):
            return None
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _normalize_pot(raw: dict[str, Any], fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(fallback or {})
    if not isinstance(raw, dict):
        raw = {}
    market = str(raw.get("market") or base.get("market") or "stock")
    pot_id = str(raw.get("id") or base.get("id") or ("stocks" if market == "stock" else "pot"))
    dex = raw.get("dex") if "dex" in raw else base.get("dex", DEX if market == "stock" else "")
    return {
        "id": pot_id,
        "label": str(raw.get("label") or base.get("label") or pot_id),
        "wallet": str(raw.get("wallet") or base.get("wallet") or STOCK_WALLET),
        "dex": "" if dex in (None, "main") else str(dex),
        "market": market,
        "blob": str(raw.get("blob") or base.get("blob") or _blob_name(pot_id, market)),
        "pot_usd": float(raw.get("pot_usd") or base.get("pot_usd") or BUDGET),
        "fixed_scale": _fixed_scale(raw.get("fixed_scale") if "fixed_scale" in raw else base.get("fixed_scale")),
        "max_leverage": float(raw.get("max_leverage") or base.get("max_leverage") or MAX_LEVERAGE),
        "name_cap_pct": float(raw.get("name_cap_pct") or base.get("name_cap_pct") or NAME_CAP),
        "max_drawdown_pct": float(raw.get("max_drawdown_pct") or base.get("max_drawdown_pct") or MAX_DRAWDOWN),
        "taker_fee": float(
            raw.get("taker_fee")
            if raw.get("taker_fee") is not None
            else base.get("taker_fee")
            if base.get("taker_fee") is not None
            else TAKER_FEE
        ),
    }


def load_copy_pots(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Read config/copy_pot.yaml. A list of pots, or the old single-pot file."""
    if path is None:
        path = Path(__file__).resolve().parents[1] / "config" / "copy_pot.yaml"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
    except OSError:
        raw = {}
    if isinstance(raw, dict) and isinstance(raw.get("pots"), list) and raw["pots"]:
        pots = []
        for index, item in enumerate(raw["pots"]):
            fallback = builtin_pots()[index] if index < len(builtin_pots()) else None
            pots.append(_normalize_pot(item if isinstance(item, dict) else {}, fallback))
        return pots
    if isinstance(raw, dict) and raw.get("wallet"):
        return [_normalize_pot(raw, builtin_pots()[0])]
    return builtin_pots()


def load_copy_config(path: str | Path | None = None) -> dict[str, Any]:
    """The stock pot. Older callers still ask for one config dict."""
    pots = load_copy_pots(path)
    for pot in pots:
        if pot.get("market") == "stock" or pot.get("id") == "stocks":
            return pot
    return pots[0]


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


def is_crypto_perp(coin: str) -> bool:
    """Main-dex perps. Skip @N spot coins and xyz: stock perps."""
    text = str(coin or "")
    if not text or text.startswith("@") or ":" in text:
        return False
    return True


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


def is_close_only(fill: dict) -> bool:
    """True when the wallet is reducing a position it already had.

    dir is the exchange label (Close Long, Long > Short, Open Short).
    startPosition is the wallet size before the fill. A close must not open
    the other side of our pot: these wallets already held the coin before we
    started, so most of a close is not ours.
    """
    direction = str(fill.get("dir") or "").strip().lower()
    if direction:
        if direction.startswith("open"):
            return False
        if (
            "close" in direction
            or ">" in direction
            or "liquidat" in direction
            or "deleverag" in direction
        ):
            return True
    start = fill.get("startPosition")
    if start is None or start == "":
        return False
    start_qty = _num(start)
    if abs(start_qty) < 1e-12:
        return False
    side = str(fill.get("side") or "").upper()
    return (start_qty > 0 and side == "A") or (start_qty < 0 and side == "B")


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
    """Paper ledger for one copied wallet. Network is only used in tick."""

    def __init__(self, store_getter: Callable[[], Any], config: dict[str, Any] | None = None, fetch: Callable | None = None) -> None:
        self._store = store_getter
        self.config = config or load_copy_config()
        self.fetch = fetch or fetch_public
        self.id = str(self.config.get("id") or "stocks")
        self.label = str(self.config.get("label") or "Copy pot")
        self.market = str(self.config.get("market") or "stock")
        self.blob = str(self.config.get("blob") or _blob_name(self.id, self.market))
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

    def accepts(self, coin: str) -> bool:
        if self.market == "crypto":
            return is_crypto_perp(coin)
        return is_stock_perp(coin)

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        store = self._store()
        saved = store.load_blob(self.blob) if store is not None else None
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
            self.blob,
            {
                "paper": True,
                "id": self.id,
                "market": self.market,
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

    def _apply_marks(self, marks: dict[str, float] | None) -> None:
        """Keep mids only for coins this pot still holds. The full book is not stored."""
        if marks:
            for coin in list(self.positions):
                number = _num(marks.get(coin))
                if number > 0:
                    self.marks[coin] = number
        for coin in list(self.marks):
            if coin not in self.positions:
                self.marks.pop(coin, None)

    def ingest_fill(self, fill: dict, scale: float) -> bool:
        """Copy one wallet fill. A repeated hash/tid is ignored. Returns True if it was new."""
        key = fill_key(fill)
        if not key or key in self._seen:
            return False
        if scale <= 0:
            return False
        coin = str(fill.get("coin") or "")
        if not self.accepts(coin):
            self._remember(key)
            return False
        when = fill.get("time")
        if self.started_at_ms is not None and when is not None and int(when) < int(self.started_at_ms):
            self._remember(key)
            return False
        price = _num(fill.get("px"))
        wallet_size = abs(_num(fill.get("sz")))
        if price <= 0 or wallet_size <= 0:
            self._remember(key)
            return False
        size = wallet_size * float(scale)
        delta = signed_delta(str(fill.get("side") or ""), size)
        current = self.positions.get(coin) or {"qty": 0.0, "entry": price}
        if is_close_only(fill):
            # A close the pot does not hold, or a close larger than the pot's size, never flips us.
            qty_now = current["qty"]
            if abs(qty_now) < 1e-12 or (qty_now > 0) == (delta > 0):
                self._remember(key)
                return False
            close_mag = min(abs(qty_now), abs(delta))
            close_delta = close_mag if delta > 0 else -close_mag
            open_delta = 0.0
        else:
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
        """Copy a batch. Scale is pot size divided by the wallet's account value."""
        self.load()
        self.wallet_account_value = float(wallet_account_value or 0)
        factor = scale_factor(self.budget, self.wallet_account_value, self.config.get("fixed_scale"))
        self.scale = factor
        copied = 0
        ordered = sorted(fills or [], key=lambda row: int(row.get("time") or 0))
        for fill in ordered:
            if self.ingest_fill(fill, factor):
                copied += 1
        self._apply_marks(marks)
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
            self.last_error = str(exc)[:200]
            self.save()
            return
        self.last_error = None
        self.ingest(fills, account, marks)
        self.save()

    def _position_rows(self) -> list[dict[str, Any]]:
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
        return positions

    def status(self) -> dict[str, Any]:
        """The small card. A few fills and a position count, not the whole ledger."""
        self.load()
        equity = self.equity()
        recent = self.fills[-RECENT_FILLS:]
        return {
            "id": self.id,
            "label": self.label,
            "market": self.market,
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
            "open_count": len(self.positions),
            "scale": None if self.scale is None else round(self.scale, 8),
            "wallet_account_value": None if self.wallet_account_value is None else round(self.wallet_account_value, 2),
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
        card["open_positions"] = self._position_rows()
        card["fills"] = list(self.fills)
        return card


class CopyPots:
    """Every configured pot. One mid download is shared by pots on the same dex."""

    def __init__(
        self,
        store_getter: Callable[[], Any],
        configs: list[dict[str, Any]] | None = None,
        fetch_mids: Callable[[str], dict[str, float]] | None = None,
        fetch_wallet: Callable[[str, str, int], tuple[float, list[dict]]] | None = None,
    ) -> None:
        self._store = store_getter
        self.pots = [CopyPot(store_getter, config) for config in (configs or load_copy_pots())]
        self.fetch_mids = fetch_mids or fetch_mids_public
        self.fetch_wallet = fetch_wallet or fetch_wallet_public

    def get(self, pot_id: str) -> CopyPot | None:
        for pot in self.pots:
            if pot.id == pot_id:
                return pot
        return None

    def tick(self, now_ms: int | None = None) -> None:
        """One poll. A pot's first poll only stamps its start, so nothing is backfilled."""
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        pending: list[CopyPot] = []
        for pot in self.pots:
            try:
                pot.load()
                if pot.started_at_ms is None:
                    pot.started_at_ms = now
                    pot.peak = max(pot.peak, pot.budget)
                    pot.save()
                    continue
                pending.append(pot)
            except Exception as exc:
                pot.last_error = str(exc)[:200]
        marks_by_dex: dict[str, dict[str, float]] = {}
        for dex in {pot.config["dex"] for pot in pending}:
            try:
                marks_by_dex[dex] = self.fetch_mids(dex) or {}
            except Exception:
                marks_by_dex[dex] = {}
        for pot in pending:
            try:
                account, fills = self.fetch_wallet(pot.config["wallet"], pot.config["dex"], int(pot.started_at_ms or now))
            except Exception as exc:
                pot.last_error = str(exc)[:200]
                pot.save()
                continue
            pot.last_error = None
            pot.ingest(fills, account, marks_by_dex.get(pot.config["dex"]) or {})
            pot.save()

    def status_cards(self) -> list[dict[str, Any]]:
        cards = []
        for pot in self.pots:
            try:
                cards.append(pot.status())
            except Exception as exc:
                cards.append(
                    {
                        "id": pot.id,
                        "label": pot.label,
                        "paper": True,
                        "budget": pot.budget,
                        "equity": pot.budget,
                        "pnl": 0,
                        "drawdown_pct": 0,
                        "halted": False,
                        "open_count": 0,
                        "recent_fills": [],
                        "note": str(exc)[:120],
                    }
                )
        return cards

    def full_state(self) -> dict[str, Any]:
        return {"paper": True, "pots": [pot.full_state() for pot in self.pots]}


def _body(payload: dict, dex: str) -> dict:
    body = dict(payload)
    if dex:
        body["dex"] = dex
    return body


def fetch_mids_public(dex: str) -> dict[str, float]:
    """All mids for one dex. Callers keep only the coins a pot still holds."""
    payload = post_info(_body({"type": "allMids"}, dex), timeout=12)
    marks: dict[str, float] = {}
    if isinstance(payload, dict):
        for coin, price in payload.items():
            number = _num(price)
            if number > 0:
                marks[str(coin)] = number
    return marks


def fetch_wallet_public(wallet: str, dex: str, start_ms: int) -> tuple[float, list[dict]]:
    """Account value and fills since the pot started. No private key."""
    state = post_info(_body({"type": "clearinghouseState", "user": wallet}, dex), timeout=12)
    account = 0.0
    if isinstance(state, dict):
        account = _num((state.get("marginSummary") or {}).get("accountValue"))
    fills: list[dict] = []
    cursor = int(start_ms)
    for _ in range(3):
        batch = post_info(
            _body({"type": "userFillsByTime", "user": wallet, "startTime": cursor}, dex),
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
    return account, fills


def fetch_public(wallet: str, dex: str, start_ms: int) -> tuple[float, dict[str, float], list[dict]]:
    """Account value, mids, and fills since the pot started. No private key."""
    account, fills = fetch_wallet_public(wallet, dex, start_ms)
    return account, fetch_mids_public(dex), fills


# Imported for tests that want the URL without calling it.
PUBLIC_INFO_URL = INFO_URL
