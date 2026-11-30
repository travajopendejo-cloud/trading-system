"""Paper-state storage.

Postgres is used when DATABASE_URL is set. With no URL the app keeps state
in memory, which is what it did before. Tests can point this at SQLite.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class StateStore:
    def __init__(self, mode: str, connection: Any | None = None) -> None:
        self.mode = mode
        self.enabled = connection is not None
        self._conn = connection
        self._lock = threading.Lock()
        self._memory: dict[str, Any] = {}
        self._heartbeat: str | None = None
        self._risk = None
        if self.enabled:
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
            import psycopg

            conn = psycopg.connect(url.replace("postgres://", "postgresql://", 1))
            return cls("postgres", conn)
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
        with self._lock:
            for statement in statements:
                self._exec(statement)
            self._commit()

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
        with self._lock:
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

    def load_blob(self, name: str) -> Any:
        if not self.enabled:
            return self._memory.get(name)
        with self._lock:
            row = self._fetchone("SELECT body FROM app_blob WHERE name = ?", (name,))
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
        with self._lock:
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

    def load_orders(self, bot: str) -> list[dict[str, Any]]:
        if not self.enabled:
            return list(self._memory.get(f"orders:{bot}") or [])
        with self._lock:
            rows = self._fetchall(
                "SELECT symbol, side, usd, price, signal_price, mode, decision_date FROM paper_orders WHERE bot = ? ORDER BY decision_date, symbol",
                (bot,),
            )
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
        with self._lock:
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

    def load_positions(self, bot: str) -> list[dict[str, Any]]:
        if not self.enabled:
            return list(self._memory.get(f"positions:{bot}") or [])
        with self._lock:
            rows = self._fetchall("SELECT payload FROM open_positions WHERE bot = ? ORDER BY symbol", (bot,))
        loaded = []
        for row in rows:
            payload = row["payload"] if isinstance(row, sqlite3.Row) else row[0]
            loaded.append(json.loads(payload))
        return loaded

    def record_equity(self, scope: str, equity: float, recorded_at: str | None = None) -> None:
        stamp = recorded_at or _now()
        if not self.enabled:
            self._memory.setdefault("equity", []).append({"scope": scope, "equity": equity, "recorded_at": stamp})
            return
        with self._lock:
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

    def equity_history(self, scope: str) -> list[dict[str, Any]]:
        if not self.enabled:
            return [row for row in self._memory.get("equity", []) if row["scope"] == scope]
        with self._lock:
            rows = self._fetchall(
                "SELECT scope, equity, recorded_at FROM equity_history WHERE scope = ? ORDER BY recorded_at, id",
                (scope,),
            )
        history = []
        for row in rows:
            if isinstance(row, sqlite3.Row):
                history.append({"scope": row["scope"], "equity": row["equity"], "recorded_at": row["recorded_at"]})
            else:
                history.append({"scope": row[0], "equity": row[1], "recorded_at": row[2]})
        return history

    def _exec(self, sql: str, params: tuple = ()) -> None:
        self._conn.execute(self._translate(sql), params)

    def _fetchone(self, sql: str, params: tuple):
        sql = self._translate(sql)
        return self._conn.execute(sql, params).fetchone()

    def _fetchall(self, sql: str, params: tuple):
        sql = self._translate(sql)
        return self._conn.execute(sql, params).fetchall()

    def _commit(self) -> None:
        self._conn.commit()

    def _translate(self, sql: str) -> str:
        if self.mode == "postgres":
            return sql.replace("?", "%s")
        return sql
