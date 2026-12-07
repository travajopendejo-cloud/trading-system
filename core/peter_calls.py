"""Peter's discretionary paper calls. A yardstick only.

The pot is $1,000. It is not part of crypto equity, the drawdown brake, or
the risk guard. Prices are the Hyperliquid marks already in memory. Funding
is ignored.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from core.live_prices import coin_for
from core.outbound import conditional_get

logger = logging.getLogger(__name__)

BUDGET = 1_000.0
FEE = 0.00045
SLIPPAGE = 0.0005
COST = FEE + SLIPPAGE
DEFAULT_RISK = 0.015
MAX_LEVERAGE = 10.0
MAX_DRAWDOWN = 0.30
POLL_SECONDS = 600
BLOB = "peter_calls"
GITHUB_URL = (
    "https://raw.githubusercontent.com/travajopendejo-cloud/trading-system"
    "/main/config/peter_calls.yaml"
)


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        try:
            moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def worse_fill(price: float, side: str, opening: bool) -> float:
    """Fee plus slippage, always against the fill."""
    pay_up = (opening and side == "long") or ((not opening) and side == "short")
    factor = (1.0 + COST) if pay_up else (1.0 - COST)
    return float(price) * factor


def parse_calls(text: str) -> dict:
    """Split a calls file into usable calls and rejected ones, with reasons."""
    try:
        loaded = yaml.safe_load(text) if text and text.strip() else {}
    except Exception:
        return {"calls": [], "invalid": [{"id": "", "symbol": "", "reason": "the calls file could not be read"}]}
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        return {"calls": [], "invalid": [{"id": "", "symbol": "", "reason": "the calls file must be a mapping"}]}
    rows = loaded.get("calls") or []
    if not isinstance(rows, list):
        return {"calls": [], "invalid": [{"id": "", "symbol": "", "reason": "calls must be a list"}]}
    calls = []
    invalid = []
    seen: set[str] = set()
    for raw in rows:
        if not isinstance(raw, dict):
            invalid.append({"id": "", "symbol": "", "reason": "a call must be a mapping"})
            continue
        spec, reason = _normalize(raw)
        if spec is None:
            invalid.append({"id": str(raw.get("id") or ""), "symbol": str(raw.get("symbol") or ""), "reason": reason})
            continue
        if spec["id"] in seen:
            invalid.append({"id": spec["id"], "symbol": spec["symbol"], "reason": "duplicate id"})
            continue
        seen.add(spec["id"])
        calls.append(spec)
    return {"calls": calls, "invalid": invalid}


def _normalize(raw: dict) -> tuple[dict | None, str]:
    call_id = str(raw.get("id") or "").strip()
    if not call_id:
        return None, "missing an id"
    symbol = coin_for(str(raw.get("symbol") or ""))
    if symbol is None:
        return None, "symbol must be BTC, ETH, SOL, or HYPE"
    side = str(raw.get("side") or "").strip().lower()
    if side not in {"long", "short"}:
        return None, "side must be long or short"
    created = _parse_time(raw.get("created_at"))
    if created is None:
        return None, "missing a created_at time"
    entry = raw.get("entry", "market")
    limit = None
    if isinstance(entry, str) and entry.strip().lower() == "market":
        entry_kind = "market"
    else:
        limit = _number(entry)
        if limit is None or limit <= 0:
            return None, "entry must be market or a price"
        entry_kind = "limit"
    stop = _number(raw.get("stop"))
    if stop is None or stop <= 0:
        return None, "missing a stop"
    if entry_kind == "limit":
        if side == "long" and stop >= float(limit):
            return None, "stop is on the wrong side"
        if side == "short" and stop <= float(limit):
            return None, "stop is on the wrong side"
    target = None
    if raw.get("target") not in (None, ""):
        target = _number(raw.get("target"))
        if target is None or target <= 0:
            return None, "target must be a price"
        if entry_kind == "limit":
            if side == "long" and target <= float(limit):
                return None, "target is on the wrong side"
            if side == "short" and target >= float(limit):
                return None, "target is on the wrong side"
    leverage = raw.get("leverage", 1)
    lev = _number(leverage)
    if lev is None:
        return None, "leverage must be a number"
    if lev > MAX_LEVERAGE:
        return None, "leverage is above 10"
    if lev < 1:
        return None, "leverage must be at least 1"
    size_usd = None
    risk_pct = None
    if raw.get("size_usd") not in (None, ""):
        size_usd = _number(raw.get("size_usd"))
        if size_usd is None or size_usd <= 0:
            return None, "size must be positive"
        if size_usd > BUDGET:
            return None, "size is bigger than the pot"
    else:
        risk_pct = DEFAULT_RISK if raw.get("risk_pct") in (None, "") else _number(raw.get("risk_pct"))
        if risk_pct is None or risk_pct <= 0 or risk_pct > 1:
            return None, "risk percent is not usable"
    close_at = None
    close_kind = None
    close_price = None
    close = raw.get("close")
    if isinstance(close, dict):
        close_at = _parse_time(close.get("at"))
        if close_at is None:
            return None, "manual close is missing a time"
        price = close.get("price", "market")
        if isinstance(price, str) and price.strip().lower() == "market":
            close_kind = "market"
        else:
            close_price = _number(price)
            if close_price is None or close_price <= 0:
                return None, "manual close price must be market or a price"
            close_kind = "price"
    return {
        "id": call_id,
        "symbol": symbol,
        "side": side,
        "entry_kind": entry_kind,
        "limit": limit,
        "stop": float(stop),
        "target": None if target is None else float(target),
        "leverage": float(lev),
        "size_usd": size_usd,
        "risk_pct": risk_pct,
        "created_at": _iso(created),
        "notes": str(raw.get("notes") or ""),
        "close_at": None if close_at is None else _iso(close_at),
        "close_kind": close_kind,
        "close_price": close_price,
    }, ""


def _size(spec: dict, raw_entry: float, budget: float) -> tuple[float, float, float] | None:
    distance = abs(raw_entry - float(spec["stop"])) / raw_entry
    if distance <= 0 or raw_entry <= 0:
        return None
    leverage = float(spec["leverage"])
    if spec.get("size_usd"):
        margin = float(spec["size_usd"])
    else:
        risk = float(budget) * float(spec.get("risk_pct") or DEFAULT_RISK)
        notional = risk / distance
        margin = notional / leverage
    margin = round(margin, 2)
    if margin <= 0 or margin > float(budget) + 1e-6:
        return None
    notional = margin * leverage
    risk_usd = distance * notional
    return margin, notional, risk_usd


class PeterCalls:
    def __init__(
        self,
        store_getter: Callable[[], Any] | None = None,
        path: str | None = None,
        url: str | None = None,
        fetch: Callable[[str, str | None], dict] | None = None,
        budget: float = BUDGET,
    ) -> None:
        self.store_getter = store_getter
        self.path = Path(path or Path(__file__).resolve().parent.parent / "config" / "peter_calls.yaml")
        self.url = GITHUB_URL if url is None else url
        self.fetch = fetch or (lambda target, etag: conditional_get(target, etag))
        self.budget = float(budget)
        self._lock = threading.Lock()
        self._blank()

    def _blank(self) -> None:
        self.rows: dict[str, dict] = {}
        self.invalid: list[dict] = []
        self.cash = self.budget
        self.peak = self.budget
        self.halted = False
        self.started_at: str | None = None
        self.baseline: dict = {}
        self.source_text = ""
        self.etag: str | None = None
        self.fetched_at: str | None = None

    def _bundled(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8")
        except OSError:
            return "calls: []\n"

    def load(self) -> None:
        self._blank()
        store = self.store_getter() if self.store_getter else None
        saved = store.load_blob(BLOB) if store is not None else None
        if isinstance(saved, dict):
            saved = json.loads(json.dumps(saved))
            self.cash = float(saved.get("cash", self.budget))
            self.peak = float(saved.get("peak", self.budget))
            self.halted = bool(saved.get("halted"))
            self.started_at = saved.get("started_at")
            self.baseline = dict(saved.get("baseline") or {})
            self.source_text = str(saved.get("source_text") or "")
            self.etag = saved.get("etag")
            self.fetched_at = saved.get("fetched_at")
            for row in saved.get("rows") or []:
                if isinstance(row, dict) and row.get("id"):
                    self.rows[str(row["id"])] = dict(row)
        if not self.source_text:
            self.source_text = self._bundled()
        self._sync(parse_calls(self.source_text))

    def _payload(self) -> dict:
        return {
            "cash": round(self.cash, 2),
            "peak": round(self.peak, 2),
            "halted": self.halted,
            "started_at": self.started_at,
            "baseline": self.baseline,
            "source_text": self.source_text,
            "etag": self.etag,
            "fetched_at": self.fetched_at,
            "rows": list(self.rows.values()),
            "budget": self.budget,
        }

    def _save(self) -> None:
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        store.save_blob(BLOB, json.loads(json.dumps(self._payload())))

    def load_text(self, text: str) -> None:
        """Replace the call list. Tests and the GitHub refresh use this."""
        with self._lock:
            self.load()
            self.source_text = text
            self._sync(parse_calls(text))
            self._save()

    def refresh_file(self, now: datetime | None = None) -> None:
        """Re-read GitHub at most every 10 minutes. A 304 leaves the list as it was."""
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        with self._lock:
            self.load()
            if self.fetched_at:
                previous = _parse_time(self.fetched_at)
                if previous is not None and moment - previous < timedelta(seconds=POLL_SECONDS):
                    return
            etag = self.etag
            url = self.url
        if not url:
            return
        try:
            result = self.fetch(url, etag) or {}
        except Exception as exc:
            logger.warning("Peter calls file was not fetched: %s", exc)
            with self._lock:
                self.load()
                self.fetched_at = _iso(moment)
                self._save()
            return
        with self._lock:
            self.load()
            self.fetched_at = _iso(moment)
            self.etag = result.get("etag") or self.etag
            if int(result.get("status") or 0) == 304:
                self._save()
                return
            body = result.get("body") or b""
            if isinstance(body, bytes):
                text = body.decode("utf-8", "replace")
            else:
                text = str(body)
            if text.strip():
                self.source_text = text
                self._sync(parse_calls(text))
            self._save()

    def _sync(self, parsed: dict) -> None:
        self.invalid = []
        for item in parsed.get("invalid") or []:
            self.invalid.append(dict(item))
            row = self.rows.get(str(item.get("id") or ""))
            if row and row.get("status") == "pending":
                row["status"] = "rejected"
                row["reason"] = item.get("reason") or ""
        for spec in parsed.get("calls") or []:
            row = self.rows.get(spec["id"])
            if row is None:
                if self.halted:
                    self.invalid.append({
                        "id": spec["id"],
                        "symbol": spec["symbol"],
                        "reason": "pot is down 30%; new calls are paused",
                    })
                    continue
                self.rows[spec["id"]] = self._pending(spec)
                continue
            if row.get("status") == "rejected" and not self.halted:
                fresh = self._pending(spec)
                fresh["status"] = "pending"
                self.rows[spec["id"]] = fresh
                continue
            if row.get("status") in {"pending", "open"}:
                self._apply(row, spec)

    def _pending(self, spec: dict) -> dict:
        row = dict(spec)
        row.update({
            "status": "pending",
            "reason": "",
            "raw_entry": None,
            "entry_fill": None,
            "exit_raw": None,
            "exit_fill": None,
            "qty": None,
            "notional": None,
            "margin": None,
            "risk_usd": None,
            "opened_at": None,
            "closed_at": None,
            "pnl": None,
            "r": None,
            "exit_reason": "",
            "mark": None,
            "upl": 0.0,
        })
        return row

    def _apply(self, row: dict, spec: dict) -> None:
        if row.get("status") == "pending":
            self.rows[spec["id"]] = self._pending(spec)
            return
        for key in ("stop", "target", "notes", "close_at", "close_kind", "close_price"):
            if key == "stop" and row.get("raw_entry"):
                raw = float(row["raw_entry"])
                stop = float(spec["stop"])
                wrong = (row["side"] == "long" and stop >= raw) or (row["side"] == "short" and stop <= raw)
                if wrong:
                    self.invalid.append({
                        "id": row["id"],
                        "symbol": row["symbol"],
                        "reason": "stop is on the wrong side",
                    })
                    continue
            row[key] = spec.get(key)

    def tick(self, now: datetime | None = None, quotes: dict | None = None, comparisons: dict | None = None) -> None:
        """Fill, stop, and target from marks already in memory. This does not download."""
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        marks = quotes or {}
        with self._lock:
            self.load()
            for row in list(self.rows.values()):
                quote = marks.get(row.get("symbol"))
                if row.get("status") == "open":
                    self._manage_open(row, moment, quote)
                elif row.get("status") == "pending":
                    self._maybe_cancel(row, moment)
            self._mark_open(marks)
            self._update_halt()
            for row in list(self.rows.values()):
                if row.get("status") == "pending":
                    self._try_open(row, moment, marks.get(row.get("symbol")))
            self._mark_open(marks)
            self._update_halt()
            self._remember_baseline(moment, comparisons or {})
            self._save()

    def _mark_open(self, quotes: dict) -> None:
        for row in self.rows.values():
            if row.get("status") != "open":
                continue
            quote = quotes.get(row.get("symbol")) or {}
            price = quote.get("price")
            if not price or quote.get("stale"):
                continue
            mark = float(price)
            row["mark"] = mark
            row["upl"] = self._upl(row, mark)

    def _upl(self, row: dict, mark: float) -> float:
        direction = 1.0 if row["side"] == "long" else -1.0
        return float(row["qty"]) * (float(mark) - float(row["entry_fill"])) * direction

    def equity(self) -> float:
        total = float(self.cash)
        for row in self.rows.values():
            if row.get("status") == "open":
                total += float(row.get("margin") or 0) + float(row.get("upl") or 0)
        return total

    def _update_halt(self) -> None:
        current = self.equity()
        if current > self.peak:
            self.peak = current
        if self.peak > 0 and current <= self.peak * (1.0 - MAX_DRAWDOWN):
            self.halted = True

    def _remember_baseline(self, now: datetime, comparisons: dict) -> None:
        if self.started_at is not None:
            return
        desk = comparisons.get("desk")
        if desk is None or float(desk) <= 0:
            return
        self.started_at = _iso(now)
        self.baseline = {
            "desk": float(desk),
            "trend": None if comparisons.get("trend") is None else float(comparisons["trend"]),
            "benchmark": None if comparisons.get("benchmark") in (None, 0, 0.0) else float(comparisons["benchmark"]),
        }

    def _maybe_cancel(self, row: dict, now: datetime) -> None:
        close_at = _parse_time(row.get("close_at"))
        if close_at is not None and now >= close_at:
            row["status"] = "cancelled"
            row["reason"] = "closed before it filled"
            row["closed_at"] = _iso(now)

    def _try_open(self, row: dict, now: datetime, quote: dict | None) -> None:
        if self.halted or row.get("status") != "pending":
            return
        created = _parse_time(row.get("created_at"))
        if created is None or now < created:
            return
        if not quote or quote.get("stale") or not quote.get("price"):
            return
        mark = float(quote["price"])
        raw = mark if row.get("entry_kind") == "market" else float(row["limit"])
        if row.get("entry_kind") == "limit":
            if row["side"] == "long" and mark > raw:
                return
            if row["side"] == "short" and mark < raw:
                return
        if row["side"] == "long" and not (float(row["stop"]) < raw):
            self._reject(row, "stop is on the wrong side")
            return
        if row["side"] == "short" and not (float(row["stop"]) > raw):
            self._reject(row, "stop is on the wrong side")
            return
        if row["side"] == "long" and mark <= float(row["stop"]):
            self._reject(row, "price is already past the stop")
            return
        if row["side"] == "short" and mark >= float(row["stop"]):
            self._reject(row, "price is already past the stop")
            return
        if row.get("target") is not None:
            target = float(row["target"])
            if row["side"] == "long" and target <= raw:
                self._reject(row, "target is on the wrong side")
                return
            if row["side"] == "short" and target >= raw:
                self._reject(row, "target is on the wrong side")
                return
        sized = _size(row, raw, self.budget)
        if sized is None or sized[0] > self.cash + 1e-6:
            self._reject(row, "size is bigger than the pot")
            return
        margin, notional, risk_usd = sized
        self.cash = round(self.cash - margin, 2)
        row.update({
            "status": "open",
            "reason": "",
            "raw_entry": raw,
            "entry_fill": worse_fill(raw, row["side"], True),
            "qty": notional / raw,
            "notional": notional,
            "margin": margin,
            "risk_usd": risk_usd,
            "opened_at": _iso(now),
            "mark": mark,
        })
        row["upl"] = self._upl(row, mark)

    def _reject(self, row: dict, reason: str) -> None:
        row["status"] = "rejected"
        row["reason"] = reason
        self.invalid.append({"id": row.get("id") or "", "symbol": row.get("symbol") or "", "reason": reason})

    def _manage_open(self, row: dict, now: datetime, quote: dict | None) -> None:
        close_at = _parse_time(row.get("close_at"))
        if close_at is not None and now >= close_at:
            if row.get("close_kind") == "price" and row.get("close_price"):
                self._close(row, now, float(row["close_price"]), "manual")
                return
            if quote and not quote.get("stale") and quote.get("price"):
                self._close(row, now, float(quote["price"]), "manual")
                return
        if not quote or quote.get("stale") or not quote.get("price"):
            return
        mark = float(quote["price"])
        if row["side"] == "long":
            if mark <= float(row["stop"]):
                self._close(row, now, mark, "stop")
            elif row.get("target") is not None and mark >= float(row["target"]):
                self._close(row, now, mark, "target")
        else:
            if mark >= float(row["stop"]):
                self._close(row, now, mark, "stop")
            elif row.get("target") is not None and mark <= float(row["target"]):
                self._close(row, now, mark, "target")

    def _close(self, row: dict, now: datetime, raw: float, reason: str) -> None:
        exit_fill = worse_fill(raw, row["side"], False)
        direction = 1.0 if row["side"] == "long" else -1.0
        pnl = float(row["qty"]) * (exit_fill - float(row["entry_fill"])) * direction
        self.cash = round(self.cash + float(row["margin"]) + pnl, 2)
        row.update({
            "status": "closed",
            "exit_raw": raw,
            "exit_fill": exit_fill,
            "pnl": round(pnl, 2),
            "r": None if not row.get("risk_usd") else round(pnl / float(row["risk_usd"]), 4),
            "closed_at": _iso(now),
            "exit_reason": reason,
            "upl": 0.0,
            "mark": raw,
        })

    def status(self, now: datetime | None = None, comparisons: dict | None = None) -> dict:
        moment = now or datetime.now(timezone.utc)
        with self._lock:
            self.load()
            return self._status(moment, comparisons or {})

    def _return(self, current: Any, start: Any) -> float | None:
        if current is None or start in (None, 0, 0.0):
            return None
        try:
            return (float(current) / float(start) - 1.0) * 100.0
        except (TypeError, ValueError, ZeroDivisionError):
            return None

    def _status(self, now: datetime, comparisons: dict) -> dict:
        equity = self.equity()
        finished = [
            row for row in self.rows.values()
            if row.get("status") == "closed" and row.get("exit_reason") in {"stop", "target", "manual"}
        ]
        wins = sum(1 for row in finished if float(row.get("pnl") or 0) > 0)
        rs = [float(row["r"]) for row in finished if row.get("r") is not None]
        invalid = list(self.invalid)
        for row in self.rows.values():
            if row.get("status") == "rejected" and row.get("reason"):
                item = {"id": row["id"], "symbol": row.get("symbol") or "", "reason": row["reason"]}
                if item not in invalid:
                    invalid.append(item)
            if row.get("status") == "pending" and self.halted:
                invalid.append({
                    "id": row["id"],
                    "symbol": row.get("symbol") or "",
                    "reason": "pot is down 30%; new calls are paused",
                })
            if row.get("status") == "cancelled":
                invalid.append({
                    "id": row["id"],
                    "symbol": row.get("symbol") or "",
                    "reason": row.get("reason") or "closed before it filled",
                })
        open_rows = []
        for row in self.rows.values():
            if row.get("status") != "open":
                continue
            upl = float(row.get("upl") or 0)
            risk = float(row.get("risk_usd") or 0)
            open_rows.append({
                "id": row["id"],
                "symbol": row["symbol"],
                "side": row["side"],
                "entry": row.get("raw_entry"),
                "fill": row.get("entry_fill"),
                "mark": row.get("mark"),
                "stop": row.get("stop"),
                "target": row.get("target"),
                "leverage": row.get("leverage"),
                "margin": row.get("margin"),
                "pnl": round(upl, 2),
                "r": None if risk <= 0 else round(upl / risk, 4),
                "opened_at": row.get("opened_at"),
                "notes": row.get("notes") or "",
            })
        closed_rows = []
        for row in sorted(finished, key=lambda item: item.get("closed_at") or ""):
            closed_rows.append({
                "id": row["id"],
                "symbol": row["symbol"],
                "side": row["side"],
                "entry": row.get("raw_entry"),
                "exit": row.get("exit_raw"),
                "pnl": row.get("pnl"),
                "r": row.get("r"),
                "reason": row.get("exit_reason"),
                "opened_at": row.get("opened_at"),
                "closed_at": row.get("closed_at"),
            })
        drop = 0.0 if self.peak <= 0 else max(0.0, (self.peak - equity) / self.peak * 100.0)
        comparison = {
            "desk_return_pct": self._return(comparisons.get("desk"), self.baseline.get("desk")),
            "trend_return_pct": self._return(comparisons.get("trend"), self.baseline.get("trend")),
            "benchmark_return_pct": self._return(comparisons.get("benchmark"), self.baseline.get("benchmark")),
        }
        return {
            "label": "Peter's calls",
            "budget": round(self.budget, 2),
            "cash": round(self.cash, 2),
            "equity": round(equity, 2),
            "return_pct": round((equity / self.budget - 1.0) * 100.0, 2),
            "peak": round(self.peak, 2),
            "drawdown_pct": round(drop, 2),
            "halted": self.halted,
            "halt_reason": "Pot is down 30%. New calls are paused." if self.halted else "",
            "open_calls": open_rows,
            "closed_calls": closed_rows,
            "closed_count": len(finished),
            "win_rate_pct": None if not finished else round(100.0 * wins / len(finished), 1),
            "average_r": None if not rs else round(sum(rs) / len(rs), 4),
            "invalid_calls": invalid,
            "started_at": self.started_at,
            "comparison": comparison,
            "funding": "Funding is ignored.",
            "cost": "0.045% fee plus 0.05% slippage per side",
            "note": (
                "Yardstick only. This pot is not part of the crypto account, "
                "so it does not change equity, drawdown, or the risk brakes. "
                "Funding is ignored. Need 20-30 closed calls before this means much."
            ),
        }
