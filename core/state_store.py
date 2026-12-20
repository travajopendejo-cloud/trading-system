"""Paper-state storage.

Postgres is used when DATABASE_URL is set. With no URL the app keeps state
in memory, which is what it did before. Tests can point this at SQLite.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _postgres_connect_kwargs() -> dict[str, int]:
    return {
        "connect_timeout": 10,
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    }


def _ipv4_addresses(host: str, port: int) -> list[str]:
    """IPv4 addresses only. Render containers cannot open the IPv6 route."""
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    found: list[str] = []
    for info in infos:
        address = info[4][0]
        if address and address not in found:
            found.append(address)
    return found


def connect_postgres(normalized: str, connect=None):
    """Connect with an IPv4 hostaddr when DNS has one. The hostname stays for TLS."""
    import psycopg

    connector = connect or psycopg.connect
    kwargs = _postgres_connect_kwargs()
    parsed = urlparse(normalized)
    query = parse_qs(parsed.query)
    if "hostaddr" in query:
        return connector(normalized, **kwargs)
    host = parsed.hostname
    port = parsed.port or 5432
    addresses = _ipv4_addresses(host, port) if host else []
    if not addresses:
        return connector(normalized, **kwargs)
    last_error: Exception | None = None
    for address in addresses:
        try:
            return connector(normalized, hostaddr=address, **kwargs)
        except Exception as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    return connector(normalized, **kwargs)


def _aborted_transaction(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "transaction is aborted" in text or type(exc).__name__ == "InFailedSqlTransaction"


def _optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class StateStore:
    def __init__(
        self,
        mode: str,
        connection: Any | None = None,
        database_url: str | None = None,
        connect: Any | None = None,
    ) -> None:
        self.mode = mode
        # A Postgres store stays enabled even if the first connect failed, so the
        # next read can reopen it instead of the process falling back to memory.
        self.enabled = connection is not None or mode == "postgres"
        self._conn = connection
        self._database_url = database_url
        self._connect = connect
        self._schema_ready = False
        self._lock = threading.Lock()
        self._memory: dict[str, Any] = {}
        self._heartbeat: str | None = None
        self._risk = None
        if connection is not None:
            self.ensure_schema()

    @classmethod
    def local(cls) -> "StateStore":
        return cls("local", None)

    @classmethod
    def sqlite(cls, path: str) -> "StateStore":
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return cls("sqlite", conn)

    @classmethod
    def from_env(cls, database_url: str | None = None) -> "StateStore":
        url = database_url if database_url is not None else os.getenv("DATABASE_URL", "")
        url = (url or "").strip()
        if not url:
            return cls.local()
        if url.startswith("sqlite:"):
            path = url.replace("sqlite:///", "", 1)
            if path in ("", ":memory:"):
                path = ":memory:"
            return cls.sqlite(path)
        if url.startswith("postgres://") or url.startswith("postgresql://"):
            normalized = url.replace("postgres://", "postgresql://", 1)

            def connect():
                return connect_postgres(normalized)

            try:
                conn = connect()
            except Exception:
                # Stay on Postgres. The next read retries the connection.
                conn = None
            return cls(
                "postgres",
                conn,
                database_url=normalized,
                connect=connect,
            )
        raise ValueError("DATABASE_URL must start with postgresql:// or sqlite:///")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def ensure_schema(self) -> None:
        statements = [
            """
            CREATE TABLE IF NOT EXISTS app_blob (
                name TEXT PRIMARY KEY,
                body TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS paper_orders (
                order_key TEXT PRIMARY KEY,
                bot TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                usd REAL NOT NULL,
                price REAL NOT NULL,
                signal_price REAL NOT NULL,
                mode TEXT NOT NULL,
                decision_date TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS open_positions (
                position_key TEXT PRIMARY KEY,
                bot TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                amount REAL NOT NULL,
                entry_price REAL,
                payload TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS equity_history (
                id INTEGER PRIMARY KEY,
                scope TEXT NOT NULL,
                equity REAL NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS trade_events (
                event_key TEXT PRIMARY KEY,
                recorded_at TEXT NOT NULL,
                bot TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                action TEXT NOT NULL,
                amount REAL NOT NULL,
                price REAL NOT NULL,
                notional_usd REAL NOT NULL,
                realized_pnl REAL,
                reason TEXT,
                backfilled INTEGER NOT NULL,
                pnl_basis TEXT,
                best_price REAL,
                floor_price REAL
            )
            """,
        ]
        if self.mode == "postgres":
            statements[3] = """
            CREATE TABLE IF NOT EXISTS equity_history (
                id BIGSERIAL PRIMARY KEY,
                scope TEXT NOT NULL,
                equity DOUBLE PRECISION NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """
        def work() -> None:
            if not self._schema_ready:
                self._ensure_schema_locked()

        self._with_db(work)

    def touch_heartbeat(self) -> str:
        stamp = _now()
        self._heartbeat = stamp
        if self.enabled:
            self.save_blob("heartbeat", {"at": stamp})
        return stamp

    def last_heartbeat(self) -> str | None:
        if self._heartbeat:
            return self._heartbeat
        saved = self.load_blob("heartbeat")
        if isinstance(saved, dict):
            self._heartbeat = saved.get("at")
        return self._heartbeat

    def save_blob(self, name: str, payload: Any) -> None:
        if not self.enabled:
            self._memory[name] = payload
            return
        body = json.dumps(payload)
        def work() -> None:
            if self.mode == "sqlite":
                self._exec(
                    "INSERT OR REPLACE INTO app_blob (name, body, updated_at) VALUES (?, ?, ?)",
                    (name, body, _now()),
                )
            else:
                self._exec(
                    """
                    INSERT INTO app_blob (name, body, updated_at) VALUES (%s, %s, %s)
                    ON CONFLICT (name) DO UPDATE SET body = EXCLUDED.body, updated_at = EXCLUDED.updated_at
                    """,
                    (name, body, _now()),
                )
            self._commit()

        self._with_db(work)

    def load_blob(self, name: str) -> Any:
        if not self.enabled:
            return self._memory.get(name)
        def work():
            return self._fetchone("SELECT body FROM app_blob WHERE name = ?", (name,))

        row = self._with_db(work)
        if row is None:
            return None
        body = row["body"] if isinstance(row, sqlite3.Row) else row[0]
        return json.loads(body)

    def bind_risk(self, risk: Any) -> None:
        self._risk = risk

    def save_bot(self, name: str, state: dict[str, Any]) -> None:
        self.save_blob(f"bot:{name}", state)
        risk = self._risk
        if risk is not None and hasattr(risk, "export_state"):
            self.save_blob("risk", risk.export_state())

    def load_bot(self, name: str) -> dict[str, Any] | None:
        saved = self.load_blob(f"bot:{name}")
        return saved if isinstance(saved, dict) else None

    def save_orders(self, bot: str, orders: list[dict[str, Any]]) -> None:
        if not self.enabled:
            self._memory[f"orders:{bot}"] = list(orders)
            return
        def work() -> None:
                for order in orders:
                    key = "|".join(
                        [
                            bot,
                            str(order.get("date") or ""),
                            str(order.get("symbol") or ""),
                            str(order.get("side") or ""),
                        ]
                    )
                    values = (
                        key,
                        bot,
                        str(order.get("symbol") or ""),
                        str(order.get("side") or ""),
                        float(order.get("usd") or 0),
                        float(order.get("price") or 0),
                        float(order.get("signal_price") or 0),
                        str(order.get("mode") or "paper"),
                        str(order.get("date") or ""),
                    )
                    if self.mode == "sqlite":
                        self._exec(
                            """
                            INSERT OR IGNORE INTO paper_orders
                            (order_key, bot, symbol, side, usd, price, signal_price, mode, decision_date)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            values,
                        )
                    else:
                        self._exec(
                            """
                            INSERT INTO paper_orders
                            (order_key, bot, symbol, side, usd, price, signal_price, mode, decision_date)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (order_key) DO NOTHING
                            """,
                            values,
                        )
                self._commit()

        self._with_db(work)

    def load_orders(self, bot: str) -> list[dict[str, Any]]:
        if not self.enabled:
            return list(self._memory.get(f"orders:{bot}") or [])
        def work():
            return self._fetchall(
                "SELECT symbol, side, usd, price, signal_price, mode, decision_date FROM paper_orders WHERE bot = ? ORDER BY decision_date, symbol",
                (bot,),
            )

        rows = self._with_db(work)
        orders = []
        for row in rows:
            item = dict(row) if isinstance(row, sqlite3.Row) else {
                "symbol": row[0],
                "side": row[1],
                "usd": row[2],
                "price": row[3],
                "signal_price": row[4],
                "mode": row[5],
                "decision_date": row[6],
            }
            if not isinstance(row, sqlite3.Row):
                orders.append(item)
                continue
            orders.append(
                {
                    "symbol": item["symbol"],
                    "side": item["side"],
                    "usd": item["usd"],
                    "price": item["price"],
                    "signal_price": item["signal_price"],
                    "mode": item["mode"],
                    "date": item["decision_date"],
                }
            )
        return orders

    def replace_positions(self, bot: str, positions: list[dict[str, Any]]) -> None:
        if not self.enabled:
            self._memory[f"positions:{bot}"] = list(positions)
            return
        def work() -> None:
                self._exec("DELETE FROM open_positions WHERE bot = ?", (bot,))
                for index, position in enumerate(positions):
                    key = f"{bot}|{position.get('symbol') or index}|{position.get('side') or 'long'}"
                    values = (
                        key,
                        bot,
                        str(position.get("symbol") or ""),
                        str(position.get("side") or "long"),
                        float(position.get("amount") or 0),
                        None if position.get("entry_price") is None else float(position["entry_price"]),
                        json.dumps(position),
                    )
                    if self.mode == "sqlite":
                        self._exec(
                            """
                            INSERT OR REPLACE INTO open_positions
                            (position_key, bot, symbol, side, amount, entry_price, payload)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            values,
                        )
                    else:
                        self._exec(
                            """
                            INSERT INTO open_positions
                            (position_key, bot, symbol, side, amount, entry_price, payload)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (position_key) DO UPDATE SET
                              amount = EXCLUDED.amount,
                              entry_price = EXCLUDED.entry_price,
                              payload = EXCLUDED.payload
                            """,
                            values,
                        )
                self._commit()

        self._with_db(work)

    def load_positions(self, bot: str) -> list[dict[str, Any]]:
        if not self.enabled:
            return list(self._memory.get(f"positions:{bot}") or [])
        def work():
            return self._fetchall("SELECT payload FROM open_positions WHERE bot = ? ORDER BY symbol", (bot,))

        rows = self._with_db(work)
        loaded = []
        for row in rows:
            payload = row["payload"] if isinstance(row, sqlite3.Row) else row[0]
            loaded.append(json.loads(payload))
        return loaded

    def record_equity(self, scope: str, equity: float, recorded_at: str | None = None) -> None:
        stamp = recorded_at or _now()
        if not self.enabled:
            rows = self._memory.setdefault("equity", [])
            rows.append({"scope": scope, "equity": equity, "recorded_at": stamp})
            if len(rows) > 500:
                del rows[:-500]
            return
        def work() -> None:
                if self.mode == "sqlite":
                    self._exec(
                        "INSERT INTO equity_history (scope, equity, recorded_at) VALUES (?, ?, ?)",
                        (scope, float(equity), stamp),
                    )
                else:
                    self._exec(
                        "INSERT INTO equity_history (scope, equity, recorded_at) VALUES (%s, %s, %s)",
                        (scope, float(equity), stamp),
                    )
                self._commit()

        self._with_db(work)

    def equity_history(self, scope: str) -> list[dict[str, Any]]:
        if not self.enabled:
            return [row for row in self._memory.get("equity", []) if row["scope"] == scope]
        def work():
            return self._fetchall(
                "SELECT scope, equity, recorded_at FROM equity_history WHERE scope = ? ORDER BY recorded_at DESC, id DESC LIMIT 500",
                (scope,),
            )

        rows = self._with_db(work)
        history = []
        for row in rows:
            if isinstance(row, sqlite3.Row):
                history.append({"scope": row["scope"], "equity": row["equity"], "recorded_at": row["recorded_at"]})
            else:
                history.append({"scope": row[0], "equity": row[1], "recorded_at": row[2]})
        history.reverse()
        return history

    def equity_rows(self) -> list[dict[str, Any]]:
        """Every stored equity point. The 500-row read is only for one bot's chart."""
        if not self.enabled:
            return list(self._memory.get("equity", []))
        def work():
            return self._fetchall(
                "SELECT scope, equity, recorded_at FROM equity_history ORDER BY recorded_at ASC, id ASC",
                (),
            )

        rows = self._with_db(work)
        found = []
        for row in rows:
            if isinstance(row, sqlite3.Row):
                found.append({"scope": row["scope"], "equity": row["equity"], "recorded_at": row["recorded_at"]})
            else:
                found.append({"scope": row[0], "equity": float(row[1]), "recorded_at": row[2]})
        return found

    def append_trade_events(self, events: list[dict[str, Any]]) -> None:
        """Insert fill rows. The same event key is kept once, so a restart does not duplicate it."""
        if not events:
            return
        if not self.enabled:
            saved = self._memory.setdefault("trade_events", {})
            for event in events:
                key = str(event.get("event_key") or "")
                if key and key not in saved:
                    saved[key] = dict(event)
            return
        def work() -> None:
                for event in events:
                    values = (
                        str(event.get("event_key") or ""),
                        str(event.get("recorded_at") or _now()),
                        str(event.get("bot") or ""),
                        str(event.get("symbol") or ""),
                        str(event.get("side") or ""),
                        str(event.get("action") or ""),
                        float(event.get("amount") or 0),
                        float(event.get("price") or 0),
                        float(event.get("notional_usd") or 0),
                        None if event.get("realized_pnl") is None else float(event["realized_pnl"]),
                        str(event.get("reason") or ""),
                        1 if event.get("backfilled") else 0,
                        str(event.get("pnl_basis") or ""),
                        None if event.get("best_price") in (None, "") else float(event["best_price"]),
                        None if event.get("floor_price") in (None, "") else float(event["floor_price"]),
                    )
                    if self.mode == "sqlite":
                        self._exec(
                            """
                            INSERT OR IGNORE INTO trade_events
                            (event_key, recorded_at, bot, symbol, side, action, amount, price,
                             notional_usd, realized_pnl, reason, backfilled, pnl_basis, best_price, floor_price)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            values,
                        )
                    else:
                        self._exec(
                            """
                            INSERT INTO trade_events
                            (event_key, recorded_at, bot, symbol, side, action, amount, price,
                             notional_usd, realized_pnl, reason, backfilled, pnl_basis, best_price, floor_price)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (event_key) DO NOTHING
                            """,
                            values,
                        )
                self._commit()

        self._with_db(work)

    def trade_events(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Newest first. limit=None is the whole log."""
        if not self.enabled:
            rows = list(self._memory.get("trade_events", {}).values())
        else:
            sql = """
                    SELECT event_key, recorded_at, bot, symbol, side, action, amount, price,
                           notional_usd, realized_pnl, reason, backfilled, pnl_basis,
                           best_price, floor_price
                    FROM trade_events
                    ORDER BY recorded_at DESC, event_key DESC
                    """
            params: tuple = ()
            if limit is not None:
                sql += " LIMIT ?"
                params = (int(limit),)
            def work():
                return self._fetchall(sql, params)

            fetched = self._with_db(work)
            rows = []
            for row in fetched:
                item = dict(row) if isinstance(row, sqlite3.Row) else {
                    "event_key": row[0],
                    "recorded_at": row[1],
                    "bot": row[2],
                    "symbol": row[3],
                    "side": row[4],
                    "action": row[5],
                    "amount": row[6],
                    "price": row[7],
                    "notional_usd": row[8],
                    "realized_pnl": row[9],
                    "reason": row[10],
                    "backfilled": row[11],
                    "pnl_basis": row[12] if len(row) > 12 else "",
                    "best_price": row[13] if len(row) > 13 else None,
                    "floor_price": row[14] if len(row) > 14 else None,
                }
                rows.append(item)
        rows.sort(key=lambda item: (str(item.get("recorded_at") or ""), str(item.get("event_key") or "")), reverse=True)
        if limit is not None:
            rows = rows[: int(limit)]
        cleaned = []
        for item in rows:
            pnl = item.get("realized_pnl")
            cleaned.append(
                {
                    "event_key": item.get("event_key"),
                    "recorded_at": item.get("recorded_at"),
                    "bot": item.get("bot"),
                    "symbol": item.get("symbol"),
                    "side": item.get("side"),
                    "action": item.get("action"),
                    "amount": float(item.get("amount") or 0),
                    "price": float(item.get("price") or 0),
                    "notional_usd": float(item.get("notional_usd") or 0),
                    "realized_pnl": None if pnl is None else float(pnl),
                    "reason": item.get("reason") or "",
                    "backfilled": bool(item.get("backfilled")),
                    "pnl_basis": item.get("pnl_basis") or "",
                    "best_price": _optional_float(item.get("best_price")),
                    "floor_price": _optional_float(item.get("floor_price")),
                }
            )
        return cleaned

    def update_trade_event(self, event: dict[str, Any]) -> None:
        """Replace the coins, fill, and P&L of one stored row. The key stays put."""
        key = str(event.get("event_key") or "")
        if not key:
            return
        if not self.enabled:
            saved = self._memory.setdefault("trade_events", {})
            current = saved.get(key)
            if current is None:
                return
            current.update(event)
            return
        values = (
            float(event.get("amount") or 0),
            float(event.get("price") or 0),
            float(event.get("notional_usd") or 0),
            None if event.get("realized_pnl") is None else float(event["realized_pnl"]),
            str(event.get("pnl_basis") or ""),
            _optional_float(event.get("best_price")),
            _optional_float(event.get("floor_price")),
            key,
        )
        def work() -> None:
            self._exec(
                """
                UPDATE trade_events
                SET amount = ?, price = ?, notional_usd = ?, realized_pnl = ?,
                    pnl_basis = ?, best_price = ?, floor_price = ?
                WHERE event_key = ?
                """,
                values,
            )
            self._commit()

        self._with_db(work)

    def _add_trade_columns(self) -> None:
        """Old databases predate the entry-basis columns. Adding them is safe to repeat."""
        wanted = (("pnl_basis", "TEXT"), ("best_price", "REAL"), ("floor_price", "REAL"))
        if self.mode == "sqlite":
            rows = self._fetchall("PRAGMA table_info(trade_events)", ())
            have = set()
            for row in rows:
                have.add(row["name"] if isinstance(row, sqlite3.Row) else row[1])
        else:
            rows = self._fetchall(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'trade_events'",
                (),
            )
            have = set()
            for row in rows:
                have.add(row["column_name"] if isinstance(row, sqlite3.Row) else row[0])
        for name, kind in wanted:
            if name in have:
                continue
            self._exec(f"ALTER TABLE trade_events ADD COLUMN {name} {kind}")
        self._commit()

    def ping(self) -> bool:
        """True when the database answers. A dropped connection is reopened first."""
        if not self.enabled or self.mode != "postgres":
            return True

        def work() -> bool:
            self._fetchone("SELECT 1", ())
            return True

        try:
            return bool(self._with_db(work))
        except Exception:
            return False

    def _with_db(self, work):
        """Run one database operation. A closed connection or an aborted transaction is retried once."""
        with self._lock:
            self._ready_locked()
            try:
                return work()
            except Exception as exc:
                if self.mode != "postgres":
                    raise
                if _aborted_transaction(exc):
                    self._rollback_locked()
                    try:
                        return work()
                    except Exception as again:
                        if not self._needs_reconnect(again):
                            raise
                        self._reconnect_locked()
                        self._ready_locked()
                        return work()
                if not self._needs_reconnect(exc):
                    raise
                self._reconnect_locked()
                self._ready_locked()
                return work()

    def _ready_locked(self) -> None:
        if self.mode != "postgres":
            return
        if self._connection_dead():
            self._reconnect_locked()
        if not self._schema_ready:
            self._ensure_schema_locked()

    def _connection_dead(self) -> bool:
        conn = self._conn
        if conn is None:
            return True
        return bool(getattr(conn, "closed", False))

    def _needs_reconnect(self, exc: BaseException) -> bool:
        if self._connection_dead():
            return True
        text = str(exc).lower()
        needles = (
            "connection is closed",
            "connection already closed",
            "server closed the connection",
            "connection reset",
            "connection timed out",
            "terminating connection",
            "could not connect",
            "connection refused",
            "ssl connection has been closed",
        )
        if any(needle in text for needle in needles):
            return True
        return type(exc).__name__ in {"OperationalError", "InterfaceError"}

    def _rollback_locked(self) -> None:
        conn = self._conn
        if conn is None or getattr(conn, "closed", False):
            self._reconnect_locked()
            return
        try:
            conn.rollback()
        except Exception:
            self._reconnect_locked()

    def _reconnect_locked(self) -> None:
        """Open a new connection. The URL is not logged."""
        if self.mode != "postgres" or self._connect is None:
            raise RuntimeError("database connection is closed")
        old = self._conn
        self._conn = None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self._conn = self._connect()
        self._schema_ready = False

    def _ensure_schema_locked(self) -> None:
        """Create tables on the open connection. The caller already holds the lock."""
        self.ensure_schema_statements()
        self._schema_ready = True

    def ensure_schema_statements(self) -> None:
        statements = [
            """
            CREATE TABLE IF NOT EXISTS app_blob (
                name TEXT PRIMARY KEY,
                body TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS paper_orders (
                order_key TEXT PRIMARY KEY,
                bot TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                usd REAL NOT NULL,
                price REAL NOT NULL,
                signal_price REAL NOT NULL,
                mode TEXT NOT NULL,
                decision_date TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS open_positions (
                position_key TEXT PRIMARY KEY,
                bot TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                amount REAL NOT NULL,
                entry_price REAL,
                payload TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS equity_history (
                id INTEGER PRIMARY KEY,
                scope TEXT NOT NULL,
                equity REAL NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS trade_events (
                event_key TEXT PRIMARY KEY,
                recorded_at TEXT NOT NULL,
                bot TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                action TEXT NOT NULL,
                amount REAL NOT NULL,
                price REAL NOT NULL,
                notional_usd REAL NOT NULL,
                realized_pnl REAL,
                reason TEXT,
                backfilled INTEGER NOT NULL,
                pnl_basis TEXT,
                best_price REAL,
                floor_price REAL
            )
            """,
        ]
        if self.mode == "postgres":
            statements[3] = """
            CREATE TABLE IF NOT EXISTS equity_history (
                id BIGSERIAL PRIMARY KEY,
                scope TEXT NOT NULL,
                equity DOUBLE PRECISION NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """
        for statement in statements:
            self._exec(statement)
        self._commit()
        self._add_trade_columns()

    def _exec(self, sql: str, params: tuple = ()) -> None:
        self._conn.execute(self._translate(sql), params)

    def _fetchone(self, sql: str, params: tuple):
        sql = self._translate(sql)
        return self._conn.execute(sql, params).fetchone()

    def _fetchall(self, sql: str, params: tuple):
        sql = self._translate(sql)
        rows = self._conn.execute(sql, params).fetchall()
        try:
            from core.outbound import note

            note("database://query", len(str(rows)))
        except Exception:
            pass
        return rows

    def _commit(self) -> None:
        self._conn.commit()

    def _translate(self, sql: str) -> str:
        if self.mode == "postgres":
            return sql.replace("?", "%s")
        return sql
