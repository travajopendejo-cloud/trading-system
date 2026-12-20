"""A dropped Postgres connection must come back without a process restart."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import socket

from core.dashboard import DashboardServer
from core.state_store import StateStore, connect_postgres


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakePostgres:
    """Enough of a connection for the blob read and write the dashboard uses."""

    def __init__(self, shared: dict):
        self.shared = shared
        self.closed = False
        self.aborted = False

    def execute(self, sql, params=()):
        if self.closed:
            raise RuntimeError("the connection is closed")
        if self.aborted:
            raise RuntimeError(
                "current transaction is aborted, commands ignored until end of transaction block"
            )
        text = " ".join(sql.split()).upper()
        if text.startswith("SELECT 1"):
            return _Cursor([(1,)])
        if "FROM APP_BLOB" in text:
            body = self.shared.get(params[0])
            return _Cursor([] if body is None else [(body,)])
        if "INSERT INTO APP_BLOB" in text:
            self.shared[params[0]] = params[1]
            return _Cursor([])
        if "INFORMATION_SCHEMA.COLUMNS" in text:
            return _Cursor([("pnl_basis",), ("best_price",), ("floor_price",)])
        return _Cursor([])

    def commit(self) -> None:
        if self.closed:
            raise RuntimeError("the connection is closed")

    def rollback(self) -> None:
        if self.closed:
            raise RuntimeError("the connection is closed")
        self.aborted = False

    def close(self) -> None:
        self.closed = True


def _store(shared, holder):
    def connect():
        conn = FakePostgres(shared)
        holder["conn"] = conn
        holder["opens"] = holder.get("opens", 0) + 1
        return conn

    conn = connect()
    store = StateStore("postgres", conn, database_url="postgresql://example", connect=connect)
    return store


_FAKE_URL = "postgresql://paper@db.example:5432/trading"


def test_postgres_connect_uses_the_resolved_ipv4_hostaddr(monkeypatch):
    seen = []

    def fake_addrinfo(host, port, family, socktype):
        assert host == "db.example"
        assert port == 5432
        assert family == socket.AF_INET
        assert socktype == socket.SOCK_STREAM
        return [(family, socktype, 6, "", ("203.0.113.10", port))]

    def fake_connect(url, **kwargs):
        seen.append((url, kwargs))
        return "connected"

    monkeypatch.setattr(socket, "getaddrinfo", fake_addrinfo)
    assert connect_postgres(_FAKE_URL, connect=fake_connect) == "connected"
    assert seen == [
        (
            _FAKE_URL,
            {
                "hostaddr": "203.0.113.10",
                "connect_timeout": 10,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 5,
            },
        )
    ]


def test_postgres_connect_tries_the_next_ipv4_address(monkeypatch):
    seen = []

    def fake_addrinfo(host, port, family, socktype):
        return [
            (family, socktype, 6, "", ("203.0.113.10", port)),
            (family, socktype, 6, "", ("203.0.113.10", port)),
            (family, socktype, 6, "", ("203.0.113.11", port)),
        ]

    def fake_connect(url, **kwargs):
        seen.append(kwargs.get("hostaddr"))
        if kwargs.get("hostaddr") == "203.0.113.10":
            raise RuntimeError("Network is unreachable")
        return "connected"

    monkeypatch.setattr(socket, "getaddrinfo", fake_addrinfo)
    assert connect_postgres(_FAKE_URL, connect=fake_connect) == "connected"
    assert seen == ["203.0.113.10", "203.0.113.11"]


def test_postgres_connect_falls_back_when_ipv4_lookup_fails(monkeypatch):
    seen = []

    def fake_addrinfo(host, port, family, socktype):
        raise socket.gaierror("no address")

    def fake_connect(url, **kwargs):
        seen.append((url, kwargs))
        return "connected"

    monkeypatch.setattr(socket, "getaddrinfo", fake_addrinfo)
    assert connect_postgres(_FAKE_URL, connect=fake_connect) == "connected"
    assert len(seen) == 1
    assert seen[0][0] == _FAKE_URL
    assert "hostaddr" not in seen[0][1]
    assert seen[0][1]["connect_timeout"] == 10


def test_postgres_connect_keeps_an_explicit_hostaddr(monkeypatch):
    seen = []

    def fake_addrinfo(*_args, **_kwargs):
        raise AssertionError("an explicit hostaddr must not be replaced")

    def fake_connect(url, **kwargs):
        seen.append((url, kwargs))
        return "connected"

    monkeypatch.setattr(socket, "getaddrinfo", fake_addrinfo)
    url = _FAKE_URL + "?hostaddr=203.0.113.20"
    assert connect_postgres(url, connect=fake_connect) == "connected"
    assert seen[0][0] == url
    assert "hostaddr" not in seen[0][1]


def test_a_closed_connection_is_reopened_and_the_read_is_retried():
    shared = {}
    holder = {}
    store = _store(shared, holder)
    store.save_blob("stock_benchmark", {"buys": [{"symbol": "AMD"}], "started_at": "kept"})
    holder["conn"].closed = True
    loaded = store.load_blob("stock_benchmark")
    assert loaded == {"buys": [{"symbol": "AMD"}], "started_at": "kept"}
    assert holder["opens"] == 2
    store.save_blob("heartbeat", {"at": "2026-12-20T00:00:00Z"})
    assert json.loads(shared["heartbeat"])["at"] == "2026-12-20T00:00:00Z"


def test_an_aborted_transaction_is_rolled_back_and_retried():
    shared = {}
    holder = {}
    store = _store(shared, holder)
    store.save_blob("risk", {"equity": 10500})
    holder["conn"].aborted = True
    loaded = store.load_blob("risk")
    assert loaded == {"equity": 10500}
    assert holder["conn"].aborted is False
    assert holder["opens"] == 1


def test_a_database_that_cannot_reconnect_fails_the_ping():
    shared = {}
    holder = {}
    store = _store(shared, holder)
    holder["conn"].closed = True

    def refuse():
        raise RuntimeError("the connection is closed")

    store._connect = refuse
    assert store.ping() is False
    try:
        store.load_blob("risk")
    except RuntimeError as exc:
        assert "connection is closed" in str(exc)
    else:
        raise AssertionError("a dead database should not look like an empty read")


def test_a_failed_startup_connect_retries_on_the_next_read():
    shared = {"stock_benchmark": json.dumps({"buys": [{"symbol": "NVDA"}], "started_at": "kept"})}
    holder = {"fail": True}

    def connect():
        if holder["fail"]:
            raise RuntimeError("could not connect")
        conn = FakePostgres(shared)
        holder["conn"] = conn
        holder["opens"] = holder.get("opens", 0) + 1
        return conn

    store = StateStore("postgres", None, database_url="postgresql://example", connect=connect)
    assert store.mode == "postgres"
    assert store.ping() is False
    holder["fail"] = False
    loaded = store.load_blob("stock_benchmark")
    assert loaded == {"buys": [{"symbol": "NVDA"}], "started_at": "kept"}
    assert store.ping() is True


def test_health_stays_fast_and_reports_a_database_that_stays_down():
    calls = {"status": 0, "db": 0}

    def status():
        calls["status"] += 1
        return {}

    def database_ok():
        calls["db"] += 1
        return False

    server = DashboardServer(
        host="127.0.0.1",
        port=18798,
        get_status=status,
        database_ok=database_ok,
    )
    server.start()
    try:
        ready = False
        for _ in range(20):
            try:
                urllib.request.urlopen("http://127.0.0.1:18798/health", timeout=1)
                ready = True
                break
            except urllib.error.HTTPError as exc:
                assert exc.code == 503
                ready = True
                break
            except Exception:
                time.sleep(0.05)
        assert ready
        try:
            urllib.request.urlopen("http://127.0.0.1:18798/health", timeout=1)
            raise AssertionError("health should not say ok while the database is down")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503
            assert json.loads(exc.read().decode()) == {"ok": False, "paper": True}
        request = urllib.request.Request("http://127.0.0.1:18798/health", method="HEAD")
        try:
            urllib.request.urlopen(request, timeout=1)
            raise AssertionError("HEAD health should not say ok while the database is down")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503
        assert calls["status"] == 0
        assert calls["db"] >= 1
    finally:
        server.stop()
