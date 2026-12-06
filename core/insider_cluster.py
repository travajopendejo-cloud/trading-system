"""Paper insider cluster-buy pot.

Filings come from SEC EDGAR only. The pot is a yardstick: it does not change
crypto equity, the risk guard, or the Bitcoin and stock pots.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, time as clock, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from core.outbound import read_http
from core.stock_benchmark import (
    EASTERN,
    FETCH_UNTIL,
    OPEN,
    in_new_york,
    is_trading_day,
    quote_is_for_session,
    session_open,
)

logger = logging.getLogger(__name__)

BLOB = "insider_cluster"
BUDGET = 10_000.0
MAX_POSITIONS = 10
FEE = 0.0005
SLIPPAGE = 0.001
COST = FEE + SLIPPAGE
MIN_DOLLARS = 10_000.0
MIN_PRICE = 5.0
HOLD_DAYS = 21
BYTE_CAP = 10_000_000
LOOKBACK_DAYS = 10
SEEN_DAYS = 15
HISTORY_DAYS = 365 * 4
MAX_PAGES = 8
FALLBACK_AGENT = "trading-system-paper research <no-reply@example.com>"
ATOM_URL = (
    "https://www.sec.gov/cgi-bin/browse-edgar"
    "?action=getcurrent&type=4&owner=include&count=100&start={start}&output=atom"
)
ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}")
_AGENT_WARNED = False


def load_insider_config(path: str | None = None) -> dict:
    file = Path(path or Path(__file__).resolve().parent.parent / "config" / "insider.yaml")
    with file.open(encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}
    fee = float(loaded.get("fee_rate") if loaded.get("fee_rate") is not None else FEE)
    slip = float(loaded.get("slippage_rate") if loaded.get("slippage_rate") is not None else SLIPPAGE)
    rps = float(loaded.get("requests_per_second") or 2)
    return {
        "budget": float(loaded.get("budget") or BUDGET),
        "max_positions": int(loaded.get("max_positions") or MAX_POSITIONS),
        "fee_rate": fee,
        "slippage_rate": slip,
        "cost": fee + slip,
        "min_cluster_dollars": float(loaded.get("min_cluster_dollars") or MIN_DOLLARS),
        "min_price": float(loaded.get("min_price") or MIN_PRICE),
        "hold_trading_days": int(loaded.get("hold_trading_days") or HOLD_DAYS),
        "daily_byte_cap": int(loaded.get("daily_byte_cap") or BYTE_CAP),
        "requests_per_second": min(2.0, rps),
    }


def resolve_user_agent() -> str:
    """SEC asks for a name and a contact email. The env var is the supported way."""
    global _AGENT_WARNED
    value = os.environ.get("SEC_USER_AGENT", "").strip()
    if value:
        return value
    if not _AGENT_WARNED:
        _AGENT_WARNED = True
        logger.warning("SEC_USER_AGENT is not set; using %s", FALLBACK_AGENT)
    return FALLBACK_AGENT


def sec_request(url: str) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        headers={
            "User-Agent": resolve_user_agent(),
            "Accept": "application/atom+xml, application/xml, text/plain, */*",
        },
    )


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _cik(value: str) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return str(int(digits)) if digits else ""


def _field(node: ET.Element, name: str) -> str:
    for child in node.iter():
        if _local(child.tag) != name:
            continue
        for grand in list(child):
            if _local(grand.tag) == "value" and (grand.text or "").strip():
                return grand.text.strip()
        if child.text and child.text.strip():
            return child.text.strip()
    return ""


def _flag(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "y", "yes"}


def _is_plan(text: str) -> bool:
    compact = text.lower().replace(" ", "")
    return "10b5-1" in compact or "10b51" in compact


def is_common_stock(title: str) -> bool:
    text = " ".join((title or "").lower().split())
    if any(bad in text for bad in ("preferred", "warrant", "option", "right", "unit", "note", "bond", "debenture")):
        return False
    return "common stock" in text or "common share" in text or "ordinary share" in text or text == "common"


def is_ceo_or_cfo(title: str) -> bool:
    text = (title or "").lower()
    return any(token in text for token in ("chief executive", "chief financial", "ceo", "cfo"))


def us_listed(exchange: str) -> bool:
    text = (exchange or "").upper().replace("NYSEAMERICAN", "NYSE AMERICAN")
    if not text:
        return False
    if any(bad in text for bad in ("OTC", "PINK", "GREY", "PNK", "EXPERT MARKET")):
        return False
    if "ARCA" in text:
        return False
    return any(token in text for token in ("NASDAQ", "NMS", "NGM", "NCM", "NYSE", "AMEX", "ASE"))


def parse_form4(xml_text: str) -> dict:
    """Open-market common-stock purchases by an officer or director."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {"purchases": [], "rejected": "unreadable"}
    doc = root if _local(root.tag) == "ownershipDocument" else None
    if doc is None:
        for node in root.iter():
            if _local(node.tag) == "ownershipDocument":
                doc = node
                break
    if doc is None:
        return {"purchases": [], "rejected": "not a form 4"}
    document_type = _field(doc, "documentType").upper().replace(" ", "")
    if document_type and document_type not in {"4", "4/A"}:
        return {"purchases": [], "rejected": "not a form 4", "document_type": document_type}
    issuer_cik = _cik(_field(doc, "issuerCik"))
    symbol = _field(doc, "issuerTradingSymbol").upper().strip()
    issuer_name = _field(doc, "issuerName")
    insider_cik = _cik(_field(doc, "rptOwnerCik"))
    insider_name = _field(doc, "rptOwnerName")
    title = _field(doc, "officerTitle")
    is_officer = _flag(_field(doc, "isOfficer"))
    is_director = _flag(_field(doc, "isDirector"))
    base = {
        "document_type": document_type or "4",
        "issuer_cik": issuer_cik,
        "issuer_symbol": symbol,
        "issuer_name": issuer_name,
        "insider_cik": insider_cik,
        "insider_name": insider_name,
        "title": title,
        "is_officer": is_officer,
        "is_director": is_director,
        "purchases": [],
        "rejected": None,
    }
    if not is_officer and not is_director:
        base["rejected"] = "not an officer or director"
        return base
    notes = {}
    for node in doc.iter():
        if _local(node.tag) == "footnote":
            notes[node.attrib.get("id", "")] = "".join(node.itertext()).strip()
    lots: dict[str, dict] = {}
    for node in list(doc):
        if _local(node.tag) != "nonDerivativeTable":
            continue
        for trade in list(node):
            if _local(trade.tag) != "nonDerivativeTransaction":
                continue
            code = _field(trade, "transactionCode").upper()
            if code != "P":
                continue
            if _field(trade, "transactionAcquiredDisposedCode").upper() not in {"", "A"}:
                continue
            if not is_common_stock(_field(trade, "securityTitle")):
                continue
            plan = _flag(_field(trade, "aff10b5One"))
            if not plan:
                for ref in trade.iter():
                    if _local(ref.tag) == "footnoteId" and _is_plan(notes.get(ref.attrib.get("id", ""), "")):
                        plan = True
                        break
            if plan:
                continue
            traded = _field(trade, "transactionDate")
            try:
                shares = float(_field(trade, "transactionShares") or 0)
                price = float(_field(trade, "transactionPricePerShare") or 0)
            except ValueError:
                continue
            if not traded or shares <= 0 or price <= 0:
                continue
            lot = lots.setdefault(traded, {"transaction_date": traded, "shares": 0.0, "dollars": 0.0})
            lot["shares"] += shares
            lot["dollars"] += shares * price
    for lot in lots.values():
        lot["price"] = lot["dollars"] / lot["shares"]
        base["purchases"].append(lot)
    if not base["purchases"] and base["rejected"] is None:
        base["rejected"] = "no qualifying purchase"
    return base


def extract_ownership_xml(text: str) -> str | None:
    for match in re.finditer(r"<XML>(.*?)</XML>", text, flags=re.IGNORECASE | re.DOTALL):
        chunk = match.group(1).strip()
        if "ownershipDocument" in chunk:
            return chunk
    stripped = text.strip()
    if stripped.startswith("<") and "ownershipDocument" in stripped:
        return stripped
    return None


def parse_atom(body: bytes) -> list[dict]:
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return []
    entries = []
    for node in root.iter():
        if _local(node.tag) != "entry":
            continue
        link = ""
        updated = ""
        form = ""
        ident = ""
        for child in list(node):
            name = _local(child.tag)
            if name == "link" and not link:
                link = child.attrib.get("href", "")
            elif name == "updated":
                updated = (child.text or "").strip()
            elif name == "id":
                ident = (child.text or "").strip()
            elif name == "category":
                form = (child.attrib.get("term") or "").strip()
        blob = " ".join((ident, link, "".join(node.itertext())))
        found = ACCESSION.search(blob)
        if not found:
            continue
        cik_match = re.search(r"/data/(\d+)/", link)
        entries.append(
            {
                "accession": found.group(0),
                "cik": cik_match.group(1) if cik_match else "",
                "updated": updated,
                "form": form or "4",
            }
        )
    return entries


def parse_form_index(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if "|" not in line:
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 5 or parts[0] not in {"4", "4/A"}:
            continue
        form, _name, cik, filed, filename = parts[:5]
        found = ACCESSION.search(filename)
        if not found or not cik.strip():
            continue
        filed_iso = filed
        if len(filed) == 8 and filed.isdigit():
            filed_iso = f"{filed[0:4]}-{filed[4:6]}-{filed[6:8]}"
        path = filename if filename.startswith("http") else "https://www.sec.gov/Archives/" + filename.lstrip("/")
        rows.append(
            {
                "form": form,
                "cik": _cik(cik),
                "filed": filed_iso,
                "accession": found.group(0),
                "url": path,
            }
        )
    return rows


def form_index_url(day: date) -> str:
    quarter = (day.month - 1) // 3 + 1
    return (
        "https://www.sec.gov/Archives/edgar/daily-index/"
        f"{day.year}/QTR{quarter}/form.{day.strftime('%Y%m%d')}.idx"
    )


def filing_txt_url(cik: str, accession: str) -> str:
    return (
        "https://www.sec.gov/Archives/edgar/data/"
        f"{_cik(cik)}/{accession.replace('-', '')}/{accession}.txt"
    )


def normalize_filed_at(value: str) -> str:
    text = (value or "").strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        day = date.fromisoformat(text)
        local = datetime(day.year, day.month, day.day, 21, 0, tzinfo=EASTERN)
        return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_moment(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def next_trading_day(day: date) -> date:
    cursor = day + timedelta(days=1)
    while not is_trading_day(cursor):
        cursor += timedelta(days=1)
    return cursor


def add_trading_days(day: date, count: int) -> date:
    cursor = day
    left = count
    while left > 0:
        cursor += timedelta(days=1)
        if is_trading_day(cursor):
            left -= 1
    return cursor


def scheduled_exit(entry: date, hold_days: int) -> date:
    """The exit session. The entry session counts as day one of the hold."""
    return add_trading_days(entry, max(int(hold_days), 1) - 1)


def entry_day_for(signal_at: str) -> date:
    """The next regular session after the filing is public.

    A filing posted before the open can use that day's session. A filing during
    or after the session waits for the following session, so a Friday close is
    never treated as Monday's price.
    """
    local = in_new_york(parse_moment(signal_at))
    if is_trading_day(local.date()) and local.time() < OPEN:
        return local.date()
    return next_trading_day(local.date())


def consecutive_trading_days(left: date, right: date) -> bool:
    start, end = sorted((left, right))
    if start == end:
        return True
    cursor = start + timedelta(days=1)
    while cursor < end:
        if is_trading_day(cursor):
            return False
        cursor += timedelta(days=1)
    return is_trading_day(start) and is_trading_day(end)


def is_routine(row: dict, purchases: list[dict]) -> bool:
    """True when this insider bought the same issuer in this month in each of the prior 3 years."""
    traded = row.get("transaction_date") or ""
    if len(traded) < 7:
        return False
    year = int(traded[:4])
    month = traded[5:7]
    needed = {year - 1, year - 2, year - 3}
    found = set()
    for other in purchases:
        if other.get("insider_cik") != row.get("insider_cik"):
            continue
        if other.get("issuer_cik") != row.get("issuer_cik"):
            continue
        other_day = other.get("transaction_date") or ""
        if len(other_day) < 7 or other_day[5:7] != month:
            continue
        other_year = int(other_day[:4])
        if other_year in needed:
            found.add(other_year)
    return found == needed


def find_clusters(purchases: list[dict], min_dollars: float = MIN_DOLLARS) -> list[dict]:
    kept = [row for row in purchases if not is_routine(row, purchases)]
    by_issuer: dict[str, list[dict]] = {}
    for row in kept:
        by_issuer.setdefault(str(row.get("issuer_cik") or row.get("symbol")), []).append(row)
    clusters = []
    for issuer, rows in by_issuer.items():
        dates = sorted({date.fromisoformat(row["transaction_date"]) for row in rows})
        if not dates:
            continue
        windows: list[list[date]] = [[dates[0]]]
        for day in dates[1:]:
            if consecutive_trading_days(windows[-1][-1], day):
                windows[-1].append(day)
            else:
                windows.append([day])
        for window in windows:
            members = [row for row in rows if date.fromisoformat(row["transaction_date"]) in window]
            insiders = {}
            for row in members:
                current = insiders.setdefault(
                    row["insider_cik"],
                    {
                        "cik": row["insider_cik"],
                        "name": row.get("insider_name") or row["insider_cik"],
                        "title": row.get("title") or "",
                        "ceo_cfo": False,
                        "filed_at": row.get("filed_at") or "",
                        "is_officer": bool(row.get("is_officer")),
                    },
                )
                current["ceo_cfo"] = current["ceo_cfo"] or is_ceo_or_cfo(row.get("title") or "")
                filed = row.get("filed_at") or ""
                if filed and (not current["filed_at"] or filed < current["filed_at"]):
                    current["filed_at"] = filed
            if len(insiders) < 2:
                continue
            dollars = sum(float(row.get("dollars") or 0) for row in members)
            if dollars < min_dollars:
                continue
            filed_times = sorted(person["filed_at"] for person in insiders.values() if person["filed_at"])
            if len(filed_times) < 2:
                continue
            sample = members[0]
            clusters.append(
                {
                    "issuer_cik": issuer,
                    "symbol": sample.get("symbol") or "",
                    "issuer_name": sample.get("issuer_name") or "",
                    "insider_ciks": sorted(insiders),
                    "insiders": list(insiders.values()),
                    "start": window[0].isoformat(),
                    "end": window[-1].isoformat(),
                    "multi_day": len(window) > 1,
                    "ceo_cfo": any(person["ceo_cfo"] for person in insiders.values()),
                    "dollars": round(dollars, 2),
                    "signal_at": filed_times[1],
                }
            )
    return rank_clusters(clusters)


def rank_clusters(clusters: list[dict]) -> list[dict]:
    """Multi-day clusters first, then a CEO or CFO, then a larger dollar total."""
    return sorted(
        clusters,
        key=lambda row: (bool(row.get("multi_day")), bool(row.get("ceo_cfo")), float(row.get("dollars") or 0)),
        reverse=True,
    )


def parse_yahoo_quote(payload: Any, symbol: str) -> dict | None:
    result = ((payload or {}).get("chart") or {}).get("result") or []
    if not result or not isinstance(result[0], dict):
        return {"symbol": symbol.upper(), "missing": True}
    meta = result[0].get("meta") or {}
    exchange = str(meta.get("fullExchangeName") or meta.get("exchangeName") or "")
    try:
        price = float(meta.get("regularMarketPrice") or 0)
        as_of = int(meta.get("regularMarketTime") or 0)
    except (TypeError, ValueError):
        return {"symbol": symbol.upper(), "missing": True, "exchange": exchange}
    if price <= 0 or as_of <= 0:
        return {"symbol": symbol.upper(), "missing": True, "exchange": exchange}
    return {"symbol": symbol.upper(), "price": price, "as_of": as_of, "exchange": exchange, "missing": False}


def fetch_charts(symbols: list[str]) -> dict[str, dict]:
    """One Yahoo daily chart per symbol. Bytes land on the Yahoo host."""
    found = {}
    for symbol in symbols:
        url = (
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{symbol}?interval=1d&range=5d"
        )
        request = urllib.request.Request(url, headers={"User-Agent": "trading-system", "Accept": "application/json"})
        try:
            payload = json.loads(read_http(request, 12).decode() or "null")
        except Exception:
            continue
        row = parse_yahoo_quote(payload, symbol)
        if row:
            found[symbol.upper()] = row
    return found


def _person_label(person: dict) -> str:
    if person.get("ceo_cfo") or is_ceo_or_cfo(person.get("title") or ""):
        role = "CEO/CFO"
    elif person.get("is_officer"):
        role = "officer"
    else:
        role = "director"
    return f"{person.get('name') or person.get('cik')} ({role})"


class InsiderBook:
    def __init__(
        self,
        store_getter: Callable[[], Any] | None = None,
        http: Callable[[str], bytes] | None = None,
        fetch_quotes: Callable[[list[str]], dict] | None = None,
        sleep: Callable[[float], None] | None = None,
        budget: float = BUDGET,
        max_positions: int = MAX_POSITIONS,
        cost: float = COST,
        min_dollars: float = MIN_DOLLARS,
        min_price: float = MIN_PRICE,
        hold_days: int = HOLD_DAYS,
        byte_cap: int = BYTE_CAP,
        min_interval: float | None = None,
    ) -> None:
        self.store_getter = store_getter
        self.http = http or self._default_http
        self.fetch_quotes = fetch_quotes or fetch_charts
        self.sleep = sleep or time.sleep
        self.budget = float(budget)
        self.max_positions = int(max_positions)
        self.cost = float(cost)
        self.min_dollars = float(min_dollars)
        self.min_price = float(min_price)
        self.hold_days = int(hold_days)
        self.byte_cap = int(byte_cap)
        self.min_interval = 0.5 if min_interval is None else float(min_interval)
        self._lock = threading.Lock()
        self._last_http = 0.0
        self._blank()

    def _blank(self) -> None:
        self.purchases: list[dict] = []
        self.seen: dict[str, str] = {}
        self.signals: list[dict] = []
        self.positions: list[dict] = []
        self.closed: list[dict] = []
        self.skipped: list[dict] = []
        self.cash = self.budget
        self.started_at: str | None = None
        self.spy_entry: float | None = None
        self.quotes: dict[str, dict] = {}
        self.sec: dict[str, Any] = {}

    def _moment(self, now: datetime | None) -> datetime:
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment

    def load(self) -> None:
        self._blank()
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        raw = store.load_blob(BLOB)
        if not isinstance(raw, dict):
            return
        saved = json.loads(json.dumps(raw))
        self.purchases = list(saved.get("purchases") or [])
        self.seen = dict(saved.get("seen") or {})
        self.signals = list(saved.get("signals") or [])
        self.positions = list(saved.get("positions") or [])
        self.closed = list(saved.get("closed") or [])
        self.skipped = list(saved.get("skipped") or [])
        self.cash = float(saved.get("cash", self.budget))
        self.started_at = saved.get("started_at")
        self.spy_entry = saved.get("spy_entry")
        self.quotes = dict(saved.get("quotes") or {})
        self.sec = dict(saved.get("sec") or {})

    def _payload(self) -> dict:
        return {
            "purchases": self.purchases,
            "seen": self.seen,
            "signals": self.signals,
            "positions": self.positions,
            "closed": self.closed,
            "skipped": self.skipped[-50:],
            "cash": round(self.cash, 2),
            "started_at": self.started_at,
            "spy_entry": self.spy_entry,
            "quotes": self.quotes,
            "sec": self.sec,
            "budget": self.budget,
        }

    def _save(self) -> None:
        store = self.store_getter() if self.store_getter else None
        if store is None:
            return
        store.save_blob(BLOB, json.loads(json.dumps(self._payload())))

    def _day(self, now: datetime) -> str:
        return in_new_york(now).date().isoformat()

    def _roll_sec(self, now: datetime) -> None:
        day = self._day(now)
        if self.sec.get("day") != day:
            self.sec = {
                "day": day,
                "bytes": 0,
                "requests": 0,
                "atom_polls": 0,
                "index_done": False,
                "paused": False,
            }

    def _prune(self, now: datetime) -> None:
        today = in_new_york(now).date()
        seen_cut = (today - timedelta(days=SEEN_DAYS)).isoformat()
        buy_cut = (today - timedelta(days=HISTORY_DAYS)).isoformat()
        self.seen = {key: value for key, value in self.seen.items() if str(value) >= seen_cut}
        self.purchases = [row for row in self.purchases if str(row.get("transaction_date") or "") >= buy_cut]

    def _default_http(self, url: str) -> bytes:
        return read_http(sec_request(url), 25)

    def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        wait = self.min_interval - (time.monotonic() - self._last_http)
        if wait > 0:
            self.sleep(wait)
        self._last_http = time.monotonic()

    def _download(self, url: str) -> bytes | None:
        with self._lock:
            self.load()
            if self.sec.get("paused") or int(self.sec.get("bytes") or 0) >= self.byte_cap:
                self.sec["paused"] = True
                self._save()
                return None
        self._throttle()
        try:
            body = self.http(url)
        except Exception as exc:
            logger.warning("SEC fetch failed for %s: %s", url, exc)
            return None
        if body is None:
            body = b""
        with self._lock:
            self.load()
            self.sec["bytes"] = int(self.sec.get("bytes") or 0) + len(body)
            self.sec["requests"] = int(self.sec.get("requests") or 0) + 1
            if self.sec["bytes"] >= self.byte_cap:
                self.sec["paused"] = True
                logger.warning("SEC daily byte cap reached at %s bytes", self.sec["bytes"])
            self._save()
        return body

    def _cap_hit(self) -> bool:
        with self._lock:
            self.load()
            return bool(self.sec.get("paused")) or int(self.sec.get("bytes") or 0) >= self.byte_cap

    def poll(self, now: datetime | None = None) -> None:
        """Weekday EDGAR check. Twice for the current feed, and the daily index after 22:30 ET."""
        moment = self._moment(now)
        with self._lock:
            self.load()
            self._roll_sec(moment)
            self._prune(moment)
            if self.sec.get("paused"):
                self._save()
                return
            do_atom = self._atom_due(moment)
            do_index = self._index_due(moment)
            if do_atom:
                self.sec["atom_polls"] = int(self.sec.get("atom_polls") or 0) + 1
            if do_index:
                self.sec["index_done"] = True
            if do_atom or do_index:
                self._save()
        if do_atom:
            self._pull_atom(moment)
        if do_index and not self._cap_hit():
            self._pull_index(moment)
        with self._lock:
            self.load()
            before = json.dumps(self._payload(), sort_keys=True)
            self._refresh_signals(moment)
            if json.dumps(self._payload(), sort_keys=True) != before:
                self._save()

    def _atom_due(self, now: datetime) -> bool:
        local = in_new_york(now)
        if not is_trading_day(local.date()) or self.sec.get("paused"):
            return False
        polls = int(self.sec.get("atom_polls") or 0)
        if polls >= 2:
            return False
        if polls == 0 and local.time() >= clock(9, 0):
            return True
        return polls == 1 and local.time() >= clock(16, 0)

    def _index_due(self, now: datetime) -> bool:
        local = in_new_york(now)
        if not is_trading_day(local.date()) or self.sec.get("paused") or self.sec.get("index_done"):
            return False
        return local.time() >= clock(22, 30)

    def _too_old(self, filed_at: str, now: datetime) -> bool:
        filed = in_new_york(parse_moment(filed_at)).date()
        return filed < in_new_york(now).date() - timedelta(days=LOOKBACK_DAYS)

    def _pull_atom(self, now: datetime) -> None:
        start = 0
        for _ in range(MAX_PAGES):
            if self._cap_hit():
                return
            body = self._download(ATOM_URL.format(start=start))
            if not body:
                return
            entries = parse_atom(body)
            if not entries:
                return
            stop = len(entries) < 100
            fresh = []
            for entry in entries:
                if entry.get("form") not in {"4", "4/A", ""}:
                    continue
                with self._lock:
                    self.load()
                    already = entry["accession"] in self.seen
                if already:
                    stop = True
                    continue
                try:
                    filed = normalize_filed_at(entry.get("updated") or "")
                except ValueError:
                    continue
                if self._too_old(filed, now):
                    stop = True
                    continue
                fresh.append((entry, filed))
            for entry, filed in fresh:
                if self._cap_hit():
                    return
                self._ingest_url(entry["accession"], entry.get("cik") or "", filed, None)
            if stop:
                return
            start += 100

    def _pull_index(self, now: datetime) -> None:
        day = in_new_york(now).date()
        body = self._download(form_index_url(day))
        if not body:
            return
        for row in parse_form_index(body.decode("utf-8", "replace")):
            if self._cap_hit():
                return
            with self._lock:
                self.load()
                already = row["accession"] in self.seen
            if already:
                continue
            try:
                filed = normalize_filed_at(row["filed"])
            except ValueError:
                continue
            self._ingest_url(row["accession"], row["cik"], filed, row["url"])

    def _ingest_url(self, accession: str, cik: str, filed_at: str, url: str | None) -> None:
        target = url or (filing_txt_url(cik, accession) if cik else "")
        if not target:
            self._remember(accession, filed_at, None)
            return
        body = self._download(target)
        if body is None:
            return
        xml_text = extract_ownership_xml(body.decode("utf-8", "replace"))
        parsed = parse_form4(xml_text) if xml_text else None
        self._remember(accession, filed_at, parsed)

    def _remember(self, accession: str, filed_at: str, parsed: dict | None) -> None:
        with self._lock:
            self.load()
            self.seen[accession] = in_new_york(parse_moment(filed_at)).date().isoformat()
            if parsed and parsed.get("purchases"):
                self._add_purchases(parsed, accession, filed_at)
            self._save()

    def _add_purchases(self, parsed: dict, accession: str, filed_at: str) -> None:
        if any(row.get("accession") == accession for row in self.purchases):
            return
        symbol = (parsed.get("issuer_symbol") or "").upper().strip()
        if symbol in {"", "NONE", "N/A", "NA", "NULL"}:
            return
        for lot in parsed["purchases"]:
            self.purchases.append(
                {
                    "accession": accession,
                    "issuer_cik": parsed.get("issuer_cik") or "",
                    "symbol": symbol,
                    "issuer_name": parsed.get("issuer_name") or symbol,
                    "insider_cik": parsed.get("insider_cik") or "",
                    "insider_name": parsed.get("insider_name") or "",
                    "title": parsed.get("title") or "",
                    "is_officer": bool(parsed.get("is_officer")),
                    "is_director": bool(parsed.get("is_director")),
                    "transaction_date": lot["transaction_date"],
                    "filed_at": filed_at,
                    "shares": lot["shares"],
                    "price": lot["price"],
                    "dollars": round(lot["dollars"], 2),
                }
            )

    def _refresh_signals(self, now: datetime) -> None:
        cutoff = in_new_york(now).date() - timedelta(days=15)
        for cluster in find_clusters(self.purchases, self.min_dollars):
            if in_new_york(parse_moment(cluster["signal_at"])).date() < cutoff:
                continue
            match = self._overlap(cluster)
            if match is None:
                self.signals.append(self._make_signal(cluster))
            elif match.get("status") == "pending":
                self._merge_signal(match, cluster)

    def _overlap(self, cluster: dict) -> dict | None:
        insiders = set(cluster["insider_ciks"])
        start = date.fromisoformat(cluster["start"])
        end = date.fromisoformat(cluster["end"])
        for signal in self.signals:
            if signal.get("issuer_cik") != cluster["issuer_cik"]:
                continue
            if not insiders & set(signal.get("insider_ciks") or []):
                continue
            other_start = date.fromisoformat(signal["start"])
            other_end = date.fromisoformat(signal["end"])
            if end < other_start and not consecutive_trading_days(end, other_start):
                continue
            if other_end < start and not consecutive_trading_days(other_end, start):
                continue
            return signal
        return None

    def _make_signal(self, cluster: dict) -> dict:
        return {
            "id": f"{cluster['issuer_cik']}|{cluster['start']}|{','.join(cluster['insider_ciks'])}",
            "status": "pending",
            "symbol": cluster["symbol"],
            "issuer_cik": cluster["issuer_cik"],
            "issuer_name": cluster["issuer_name"],
            "insider_ciks": list(cluster["insider_ciks"]),
            "insiders": [_person_label(person) for person in cluster["insiders"]],
            "start": cluster["start"],
            "end": cluster["end"],
            "multi_day": bool(cluster["multi_day"]),
            "ceo_cfo": bool(cluster["ceo_cfo"]),
            "dollars": cluster["dollars"],
            "signal_at": cluster["signal_at"],
            "skip_reason": "",
        }

    def _merge_signal(self, signal: dict, cluster: dict) -> None:
        signal["insider_ciks"] = sorted(set(signal.get("insider_ciks") or []) | set(cluster["insider_ciks"]))
        signal["insiders"] = [_person_label(person) for person in cluster["insiders"]]
        signal["start"] = min(signal["start"], cluster["start"])
        signal["end"] = max(signal["end"], cluster["end"])
        signal["multi_day"] = bool(cluster["multi_day"] or signal.get("multi_day") or signal["start"] != signal["end"])
        signal["ceo_cfo"] = bool(cluster["ceo_cfo"] or signal.get("ceo_cfo"))
        signal["dollars"] = cluster["dollars"]
        if cluster["signal_at"] < signal["signal_at"]:
            signal["signal_at"] = cluster["signal_at"]

    def tick(self, now: datetime | None = None) -> None:
        """Mark open positions and fill the next session. This does not call the SEC."""
        moment = self._moment(now)
        with self._lock:
            self.load()
            before = json.dumps(self._payload(), sort_keys=True)
            self._refresh_signals(moment)
            needed = self._symbols_due(moment)
            have = {symbol for symbol, row in self.quotes.items() if row.get("day") == self._day(moment)}
            if json.dumps(self._payload(), sort_keys=True) != before:
                self._save()
        missing = [symbol for symbol in needed if symbol not in have]
        fetched: dict[str, dict] = {}
        if missing and self._price_window(moment):
            try:
                fetched = self.fetch_quotes(missing) or {}
            except Exception as exc:
                logger.warning("Insider price fetch failed: %s", exc)
                fetched = {}
        with self._lock:
            self.load()
            before = json.dumps(self._payload(), sort_keys=True)
            self._refresh_signals(moment)
            if missing and self._price_window(moment):
                day = self._day(moment)
                for symbol in missing:
                    row = fetched.get(symbol) or fetched.get(symbol.upper())
                    if row:
                        stored = dict(row)
                        stored["day"] = day
                        self.quotes[symbol] = stored
                    else:
                        self.quotes[symbol] = {"day": day, "error": True}
            self._trade(moment)
            if json.dumps(self._payload(), sort_keys=True) != before:
                self._save()

    def _price_window(self, now: datetime) -> bool:
        local = in_new_york(now)
        return is_trading_day(local.date()) and OPEN <= local.time() <= FETCH_UNTIL

    def _symbols_due(self, now: datetime) -> list[str]:
        today = in_new_york(now).date()
        symbols = [row["symbol"] for row in self.positions]
        due = False
        for signal in self.signals:
            if signal.get("status") != "pending":
                continue
            if today >= entry_day_for(signal["signal_at"]):
                symbols.append(signal["symbol"])
                due = True
        if self.positions or self.started_at or due:
            symbols.append("SPY")
        ordered = []
        for symbol in symbols:
            if symbol and symbol not in ordered:
                ordered.append(symbol)
        return ordered

    def _trade(self, now: datetime) -> None:
        self._exit_due(now)
        self._enter_due(now)

    def _quote_fresh(self, symbol: str, now: datetime) -> dict | None:
        row = self.quotes.get(symbol) or {}
        if row.get("error") or row.get("missing") or not row.get("price"):
            return None
        if not quote_is_for_session(int(row.get("as_of") or 0), now):
            return None
        return row

    def _exit_due(self, now: datetime) -> None:
        today = in_new_york(now).date()
        still_open = []
        for pos in self.positions:
            if today < date.fromisoformat(pos["exit_on"]):
                still_open.append(pos)
                continue
            quote = self._quote_fresh(pos["symbol"], now)
            if quote is None:
                still_open.append(pos)
                continue
            price = float(quote["price"])
            proceeds = float(pos["shares"]) * price * (1.0 - self.cost)
            spent = float(pos["spent"])
            pnl = proceeds - spent
            closed = dict(pos)
            closed.update(
                {
                    "exit_price": round(price, 4),
                    "exit_date": today.isoformat(),
                    "proceeds": round(proceeds, 2),
                    "pnl": round(pnl, 2),
                    "return_pct": round((pnl / spent) * 100.0, 2) if spent else None,
                }
            )
            self.closed.append(closed)
            self.cash = round(self.cash + proceeds, 2)
            for signal in self.signals:
                if signal.get("id") == pos.get("signal_id"):
                    signal["status"] = "closed"
        self.positions = still_open

    def _enter_due(self, now: datetime) -> None:
        today = in_new_york(now).date()
        due = [
            signal
            for signal in self.signals
            if signal.get("status") == "pending" and today >= entry_day_for(signal["signal_at"])
        ]
        due.sort(key=lambda row: (bool(row.get("multi_day")), bool(row.get("ceo_cfo")), float(row.get("dollars") or 0)), reverse=True)
        slots = self.max_positions - len(self.positions)
        for signal in due:
            if slots <= 0:
                self._skip(signal, "book full")
                continue
            outcome = self._try_enter(signal, now)
            if outcome == "entered":
                slots -= 1
            elif outcome == "wait":
                # A better signal is still waiting on today's price. Don't fill its slot
                # with a weaker name, and don't log it as skipped.
                break

    def _try_enter(self, signal: dict, now: datetime) -> str:
        row = self.quotes.get(signal["symbol"]) or {}
        if row.get("error") or not row:
            return "wait"
        if row.get("missing") or not row.get("price"):
            self._skip(signal, "no Yahoo price")
            return "skipped"
        if not quote_is_for_session(int(row.get("as_of") or 0), now):
            return "wait"
        price = float(row["price"])
        if price < self.min_price:
            self._skip(signal, "price under $5")
            return "skipped"
        if signal["symbol"] != "SPY" and not us_listed(str(row.get("exchange") or "")):
            self._skip(signal, "not a US listed exchange")
            return "skipped"
        spend = round(min(self.budget / self.max_positions, self.cash), 2)
        if spend < 50:
            self._skip(signal, "not enough cash")
            return "skipped"
        fill = price * (1.0 + self.cost)
        shares = spend / fill
        self.cash = round(self.cash - spend, 2)
        today = in_new_york(now).date()
        if self.started_at is None:
            self.started_at = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        spy = self._quote_fresh("SPY", now)
        if self.spy_entry is None and spy is not None:
            self.spy_entry = float(spy["price"])
        self.positions.append(
            {
                "signal_id": signal["id"],
                "symbol": signal["symbol"],
                "insiders": list(signal.get("insiders") or []),
                "entry_price": round(price, 4),
                "fill_price": round(fill, 4),
                "shares": shares,
                "spent": spend,
                "entry_date": today.isoformat(),
                "exit_on": scheduled_exit(today, self.hold_days).isoformat(),
                "dollars": signal.get("dollars"),
                "multi_day": bool(signal.get("multi_day")),
            }
        )
        signal["status"] = "open"
        logger.info("Paper insider entry %s at $%s", signal["symbol"], round(price, 4))
        return "entered"

    def _skip(self, signal: dict, reason: str) -> None:
        signal["status"] = "skipped"
        signal["skip_reason"] = reason
        self.skipped.append(
            {
                "id": signal.get("id"),
                "symbol": signal.get("symbol"),
                "reason": reason,
                "at": signal.get("signal_at"),
            }
        )
        self.skipped = self.skipped[-50:]
        logger.info("Skipped insider signal %s: %s", signal.get("symbol"), reason)

    def status(self, now: datetime | None = None) -> dict:
        moment = self._moment(now)
        with self._lock:
            self.load()
            return self._status(moment)

    def _status(self, now: datetime) -> dict:
        today = self._day(now)
        sec = self.sec if self.sec.get("day") == today else {
            "day": today,
            "bytes": 0,
            "requests": 0,
            "atom_polls": 0,
            "index_done": False,
            "paused": False,
        }
        equity = float(self.cash)
        open_rows = []
        for pos in self.positions:
            quote = self.quotes.get(pos["symbol"]) or {}
            price = quote.get("price")
            fresh = bool(price) and quote_is_for_session(int(quote.get("as_of") or 0), now)
            value = float(pos["shares"]) * float(price) if price else float(pos["spent"])
            equity += value
            spent = float(pos["spent"])
            ret = ((value / spent) - 1.0) * 100.0 if price and spent else None
            open_rows.append(
                {
                    "symbol": pos["symbol"],
                    "insiders": list(pos.get("insiders") or []),
                    "entry_price": pos.get("entry_price"),
                    "current_price": None if not price else round(float(price), 4),
                    "return_pct": None if ret is None else round(ret, 2),
                    "shares": pos.get("shares"),
                    "spent": spent,
                    "entry_date": pos.get("entry_date"),
                    "exit_on": pos.get("exit_on"),
                    "stale": not fresh,
                }
            )
        wins = sum(1 for row in self.closed if float(row.get("pnl") or 0) > 0)
        closed_n = len(self.closed)
        spy_now = (self.quotes.get("SPY") or {}).get("price")
        spy_return = None
        if spy_now and self.spy_entry:
            spy_return = (float(spy_now) / float(self.spy_entry) - 1.0) * 100.0
        pot_return = ((equity / self.budget) - 1.0) * 100.0 if self.started_at else None
        skipped_full = sum(1 for row in self.skipped if row.get("reason") == "book full")
        if not is_trading_day(in_new_york(now).date()):
            schedule = "SEC filings are checked on US weekdays, about twice, plus the daily index after 22:30 Eastern."
        elif sec.get("paused"):
            schedule = "SEC downloads are paused today because the daily byte cap was hit."
        else:
            schedule = "SEC filings are checked about twice on US weekdays, plus the daily index after 22:30 Eastern."
        return {
            "label": "Paper insider cluster-buy",
            "budget": round(self.budget, 2),
            "cash": round(self.cash, 2),
            "equity": round(equity, 2),
            "return_pct": None if pot_return is None else round(pot_return, 2),
            "spy_return_pct": None if spy_return is None else round(spy_return, 2),
            "open_positions": open_rows,
            "open_count": len(open_rows),
            "closed_trades": [
                {
                    "symbol": row.get("symbol"),
                    "insiders": list(row.get("insiders") or []),
                    "entry_price": row.get("entry_price"),
                    "exit_price": row.get("exit_price"),
                    "pnl": row.get("pnl"),
                    "return_pct": row.get("return_pct"),
                    "entry_date": row.get("entry_date"),
                    "exit_date": row.get("exit_date"),
                }
                for row in self.closed[-10:]
            ],
            "closed_count": closed_n,
            "wins": wins,
            "win_rate_pct": None if not closed_n else round(wins / closed_n * 100.0, 1),
            "skipped_full": skipped_full,
            "pending": sum(1 for row in self.signals if row.get("status") == "pending"),
            "sec_bytes_today": int(sec.get("bytes") or 0),
            "sec_requests_today": int(sec.get("requests") or 0),
            "sec_byte_cap": self.byte_cap,
            "sec_paused": bool(sec.get("paused")),
            "started_at": self.started_at,
            "schedule": schedule,
            "cost": "0.05% fee plus 0.10% slippage per side",
            "delayed": "US prices may be delayed.",
            "source": "SEC EDGAR Form 4",
            "note": (
                "Yardstick only. This pot is not part of the crypto account, "
                "the Bitcoin buyer, or the stock pot. It buys a cluster of insider "
                "purchases and holds for 21 trading days. US prices may be delayed."
            ),
        }
