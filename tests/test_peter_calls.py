"""Peter's calls are a paper scorecard. They do not touch the crypto account."""

from datetime import datetime, timedelta, timezone

import pytest

from core.config import load_global_config
from core.dashboard import DASHBOARD_HTML
from core.orchestrator import Orchestrator
from core.outbound import conditional_request
from core.peter_calls import COST, PeterCalls, parse_calls, worse_fill
from core.risk import RiskManager
from core.state_store import StateStore

T0 = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 12, 7, 12, 5, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 7, 13, 0, tzinfo=timezone.utc)


def _call(**overrides) -> str:
    row = {
        "id": "btc-1",
        "symbol": "BTC",
        "side": "long",
        "entry": "market",
        "stop": 90,
        "created_at": "2026-12-07T12:00:00Z",
    }
    row.update(overrides)
    lines = ["calls:", "  - id: " + str(row["id"])]
    for key, value in row.items():
        if key == "id":
            continue
        if isinstance(value, str):
            lines.append(f"    {key}: {value}")
        else:
            lines.append(f"    {key}: {value}")
    return "\n".join(lines) + "\n"


def _book(store, text=None, **kwargs):
    book = PeterCalls(lambda: store, url="", **kwargs)
    if text is not None:
        book.load_text(text)
    return book


def _mark(price, stale=False):
    return {"BTC": {"price": price, "stale": stale}}


def test_validation_rejects_bad_calls():
    parsed = parse_calls(
        "calls:\n"
        "  - {id: a, symbol: BTC, side: long, entry: market, created_at: '2026-12-07T12:00:00Z'}\n"
        "  - {id: b, symbol: BTC, side: long, entry: 100, stop: 110, created_at: '2026-12-07T12:00:00Z'}\n"
        "  - {id: c, symbol: BTC, side: long, entry: market, stop: 90, leverage: 11, created_at: '2026-12-07T12:00:00Z'}\n"
        "  - {id: d, symbol: BTC, side: long, entry: market, stop: 90, size_usd: 1500, created_at: '2026-12-07T12:00:00Z'}\n"
    )
    reasons = {row["id"]: row["reason"] for row in parsed["invalid"]}
    assert reasons["a"] == "missing a stop"
    assert reasons["b"] == "stop is on the wrong side"
    assert reasons["c"] == "leverage is above 10"
    assert reasons["d"] == "size is bigger than the pot"
    assert parsed["calls"] == []


def test_market_fill_uses_the_next_fresh_mark_and_risk_size():
    store = StateStore.local()
    book = _book(store, _call())
    book.tick(T0 - timedelta(minutes=1), _mark(100))
    assert book.rows["btc-1"]["status"] == "pending"
    book.tick(T1, _mark(100, stale=True))
    assert book.rows["btc-1"]["status"] == "pending"
    book.tick(T1, _mark(100))
    row = book.rows["btc-1"]
    assert row["status"] == "open"
    assert row["margin"] == 150
    assert row["notional"] == 150
    assert row["qty"] == pytest.approx(1.5)
    assert row["entry_fill"] == pytest.approx(100 * (1 + COST))
    assert row["raw_entry"] == 100
    again = _book(store)
    again.tick(T1, _mark(100))
    assert again.rows["btc-1"]["status"] == "open"
    assert again.cash == book.cash


def test_a_market_stop_on_the_wrong_side_is_rejected_at_the_fill():
    store = StateStore.local()
    book = _book(store, _call(stop=110))
    book.tick(T1, _mark(100))
    assert book.rows["btc-1"]["status"] == "rejected"
    assert book.rows["btc-1"]["reason"] == "stop is on the wrong side"


def test_limit_fills_when_price_touches_and_stop_and_target_use_the_mark():
    store = StateStore.local()
    book = _book(store, _call(entry=100, stop=90, target=110))
    book.tick(T1, _mark(101))
    assert book.rows["btc-1"]["status"] == "pending"
    book.tick(T1, _mark(100))
    assert book.rows["btc-1"]["status"] == "open"
    assert book.rows["btc-1"]["raw_entry"] == 100
    book.tick(T1, _mark(80, stale=True))
    assert book.rows["btc-1"]["status"] == "open"
    book.tick(T1, _mark(89))
    closed = book.rows["btc-1"]
    assert closed["status"] == "closed"
    assert closed["exit_reason"] == "stop"
    assert closed["pnl"] < 0
    assert closed["r"] < -1

    other = _book(StateStore.local(), _call(id="btc-target", entry=100, stop=90, target=110))
    other.tick(T1, _mark(100))
    other.tick(T2, _mark(112))
    assert other.rows["btc-target"]["exit_reason"] == "target"
    assert other.rows["btc-target"]["pnl"] > 0
    page = other.status()
    assert page["closed_count"] == 1
    assert page["win_rate_pct"] == 100.0
    assert page["average_r"] == pytest.approx(other.rows["btc-target"]["r"])


def test_manual_close_uses_a_price_or_the_next_mark():
    store = StateStore.local()
    text = _call() + "    close:\n      at: \"2026-12-07T13:00:00Z\"\n      price: 105\n"
    book = _book(store, text)
    book.tick(T1, _mark(100))
    assert book.rows["btc-1"]["status"] == "open"
    book.tick(T2, _mark(100))
    row = book.rows["btc-1"]
    assert row["status"] == "closed"
    assert row["exit_reason"] == "manual"
    assert row["exit_raw"] == 105
    assert row["exit_fill"] == pytest.approx(worse_fill(105, "long", False))

    market = _book(StateStore.local(), _call(id="btc-mkt") + "    close:\n      at: \"2026-12-07T13:00:00Z\"\n      price: market\n")
    market.tick(T1, _mark(100))
    market.tick(T2, _mark(107, stale=True))
    assert market.rows["btc-mkt"]["status"] == "open"
    market.tick(T2, _mark(107))
    assert market.rows["btc-mkt"]["exit_raw"] == 107
    assert market.rows["btc-mkt"]["exit_reason"] == "manual"


def test_short_stop_and_a_thirty_percent_drawdown_blocks_new_calls():
    store = StateStore.local()
    book = _book(store, _call(id="sol-short", symbol="SOL", side="short", stop=110))
    book.tick(T1, {"SOL": {"price": 100, "stale": False}})
    assert book.rows["sol-short"]["status"] == "open"
    book.tick(T2, {"SOL": {"price": 111, "stale": False}})
    assert book.rows["sol-short"]["exit_reason"] == "stop"
    assert book.rows["sol-short"]["pnl"] < 0

    crushed = _book(StateStore.local(), _call(id="big", size_usd=1000, stop=50))
    crushed.tick(T1, _mark(100))
    assert crushed.rows["big"]["status"] == "open"
    crushed.tick(T2, _mark(70))
    assert crushed.halted is True
    crushed.load_text(_call(id="big", size_usd=1000, stop=50) + _call(id="later").replace("calls:\n", ""))
    crushed.tick(T2, _mark(100))
    assert "later" not in crushed.rows
    assert any(row["reason"].startswith("pot is down 30%") for row in crushed.invalid)


def test_etag_poll_skips_unchanged_bytes_for_ten_minutes():
    seen = []
    bodies = {"calls": "calls:\n  - {id: a, symbol: ETH, side: long, entry: market, stop: 90, created_at: '2026-12-07T12:00:00Z'}\n"}

    def fetch(url, etag):
        seen.append(etag)
        if etag:
            return {"status": 304, "body": b"", "etag": etag}
        return {"status": 200, "body": bodies["calls"].encode(), "etag": '"v1"'}

    store = StateStore.local()
    book = PeterCalls(lambda: store, fetch=fetch, url="https://example.test/peter_calls.yaml")
    book.refresh_file(T0)
    book.refresh_file(T0 + timedelta(minutes=5))
    assert seen == [None]
    assert "a" in book.rows
    book.refresh_file(T0 + timedelta(minutes=11))
    assert seen == [None, '"v1"']
    assert book.rows["a"]["status"] == "pending"
    request = conditional_request("https://example.test/peter_calls.yaml", '"v1"')
    assert request.get_header("If-none-match") == '"v1"'


def test_comparison_is_measured_from_the_pot_start():
    store = StateStore.local()
    book = _book(store, "calls: []\n")
    book.tick(T0, {}, {"desk": 800, "trend": 8600, "benchmark": 2000})
    book.tick(T1, {}, {"desk": 880, "trend": 8170, "benchmark": 2100})
    page = book.status(T1, {"desk": 880, "trend": 8170, "benchmark": 2100})
    assert page["comparison"]["desk_return_pct"] == pytest.approx(10.0)
    assert page["comparison"]["trend_return_pct"] == pytest.approx((8170 / 8600 - 1) * 100)
    assert page["comparison"]["benchmark_return_pct"] == pytest.approx(5.0)
    assert page["funding"] == "Funding is ignored."
    assert "20-30" in page["note"]


def test_peter_calls_do_not_change_crypto_equity(monkeypatch):
    monkeypatch.setattr("core.orchestrator.live_quote", lambda symbol: {"price": 50_000, "stale": False})
    monkeypatch.setattr("core.orchestrator.cached_quote", lambda symbol: {"price": 50_000, "stale": False})
    config = load_global_config("config/global.yaml")
    orchestrator = Orchestrator(config)
    orchestrator.risk = RiskManager(initial_equity=10_000)
    page = orchestrator.get_status()
    assert page["equity"] == pytest.approx(10_000)
    assert orchestrator.risk.halted is False
    assert orchestrator.guard.peak == pytest.approx(10_000)
    assert page["peter_calls"]["budget"] == 1000
    assert page["peter_calls"]["equity"] == pytest.approx(1000)
    assert page["peter_calls"]["open_calls"] == []
    assert page["peter_calls"]["closed_count"] == 0
    assert "peter-calls-body" in DASHBOARD_HTML
    assert "20-30 closed calls" in DASHBOARD_HTML
