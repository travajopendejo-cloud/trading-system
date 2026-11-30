"""Paper copy-test maths, exits, and socket fallback. No network and no live copying."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.request

import pytest
from datetime import datetime, timedelta, timezone

from core.dashboard import DASHBOARD_HTML, DashboardServer
from core.state_store import StateStore
from meme_sniper.core.copy_feed import CopyFeed, logs_subscribe_request, safe_feed_label, signature_from_logs, ws_url_for
from meme_sniper.core.copy_live import owner_deltas
from meme_sniper.core.copy_test import (
    COPY_TEST_WALLETS,
    CopyBook,
    fill_price,
    latency_seconds,
    median,
    return_pct,
    slippage_pct,
)
from meme_sniper.core.settings import load_sniper_config

DECU = "4vw54BmAogeRV3vPKWyFet5yf8DTLcREzdSzx4rw9Ud9"
MINT = "Hyqxt1vPTpCmgWpSeYygyuRL25b5CBVuqWGAHpyYpump"


def test_latency_slippage_and_returns():
    start = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    seen = start + timedelta(seconds=4)
    assert latency_seconds(start, seen) == 4
    assert fill_price(1.05, "buy") == 1.05 * 1.02
    assert fill_price(1.40, "sell") == 1.40 * 0.98
    assert slippage_pct(1.0, 1.071) == pytest.approx(7.1)
    assert return_pct(1.0, 1.5) == 50
    assert median([10, 1, 4]) == 4
    assert median([1, 10]) == 5.5
    assert "SECRET" not in safe_feed_label("https://mainnet.helius-rpc.com/?api-key=SECRET")
    assert ws_url_for("https://api.mainnet-beta.solana.com").startswith("wss://")
    assert logs_subscribe_request(DECU, 1)["method"] == "logsSubscribe"
    note = {"params": {"result": {"value": {"signature": "sig1"}}}}
    assert signature_from_logs(note) == "sig1"


def test_wallet_sell_stop_and_time_exits_and_the_log():
    store = StateStore.local()
    book = CopyBook(lambda: store)
    start = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    opened = book.open_copy(
        wallet="Decu",
        wallet_address=DECU,
        token=MINT,
        symbol="MEME",
        wallet_time=start,
        wallet_price=1.0,
        observed_price=1.05,
        observed_time=start + timedelta(seconds=4),
        signature="buy1",
    )
    assert opened is not None
    assert opened["latency_seconds"] == 4
    assert opened["our_price"] == 1.05 * 1.02
    closed = book.close_copy(
        wallet_address=DECU,
        token=MINT,
        observed_price=1.40,
        observed_time=start + timedelta(minutes=5),
        reason="wallet sell",
        wallet_exit_price=1.50,
    )
    assert closed["wallet_return_pct"] == 50
    assert closed["our_return_pct"] == pytest.approx(return_pct(opened["our_price"], 1.40 * 0.98), abs=0.001)
    assert closed["our_pnl_usd"] == round(10 * closed["our_return_pct"] / 100.0, 4)
    log = store.trade_events()
    assert {row["action"] for row in log} == {"open", "close"}
    assert all(row["bot"] == "copy_test" and row["reason"] == "copy_test" for row in log)

    stopped = book.open_copy(
        wallet="Decu",
        wallet_address=DECU,
        token=MINT + "stop",
        symbol="DOWN",
        wallet_time=start,
        wallet_price=1.0,
        observed_price=1.0,
        observed_time=start,
        signature="buy2",
    )
    assert book.mark(DECU, MINT + "stop", stopped["our_price"] * 0.50, start + timedelta(minutes=1))["exit_reason"] == "stop"

    aged = book.open_copy(
        wallet="Cented",
        wallet_address=COPY_TEST_WALLETS[2]["address"],
        token=MINT + "time",
        symbol="OLD",
        wallet_time=start,
        wallet_price=2.0,
        observed_price=2.0,
        observed_time=start,
        signature="buy3",
    )
    assert book.mark(aged["wallet_address"], aged["token"], 2.0, start + timedelta(hours=24))["exit_reason"] == "time"
    summary = {row["wallet"]: row for row in book.summary()}
    assert summary["Decu"]["trades"] == 2
    assert summary["Decu"]["median_latency_seconds"] == 2
    assert summary["Cented"]["trades"] == 1
    assert load_sniper_config()["sources"]["wallet_copy"] is False
    assert [row["name"] for row in COPY_TEST_WALLETS] == ["Decu", "Trunoest", "Cented", "Cap", "Johnson", "Numero"]


def test_bucket_stops_at_ten_positions():
    book = CopyBook()
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    for index in range(10):
        assert book.open_copy(
            wallet="Cap",
            wallet_address="CAPn1yH4oSywsxGU456jfgTrSSUidf9jgeAnHceNUJdw",
            token=f"mint{index}",
            symbol=f"M{index}",
            wallet_time=now,
            wallet_price=1,
            observed_price=1,
            observed_time=now,
            signature=f"s{index}",
        )
    assert book.open_copy(
        wallet="Cap",
        wallet_address="CAPn1yH4oSywsxGU456jfgTrSSUidf9jgeAnHceNUJdw",
        token="mint-extra",
        symbol="NO",
        wallet_time=now,
        wallet_price=1,
        observed_price=1,
        observed_time=now,
    ) is None
    assert book.capital == 0


def test_socket_drop_falls_back_to_poll_and_reconnects():
    calls = {"listen": 0, "poll": 0}

    async def listen():
        calls["listen"] += 1
        if calls["listen"] == 1:
            raise ConnectionError("dropped")

    async def poll():
        calls["poll"] += 1

    feed = CopyFeed(listen=listen, poll=poll, poll_interval=0)

    async def exercise():
        await feed.step()
        assert feed.mode == "poll"
        assert feed.connected is False
        assert feed.reconnects == 1
        assert calls["poll"] == 1
        await feed.step()
        assert feed.mode == "websocket"
        assert feed.connected is True
        assert feed.reconnects == 1

    asyncio.run(exercise())
    tx = {
        "meta": {
            "preTokenBalances": [
                {"owner": DECU, "mint": MINT, "uiTokenAmount": {"uiAmount": 0}},
                {"owner": DECU, "mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "uiTokenAmount": {"uiAmount": 20}},
            ],
            "postTokenBalances": [
                {"owner": DECU, "mint": MINT, "uiTokenAmount": {"uiAmount": 5}},
                {"owner": DECU, "mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "uiTokenAmount": {"uiAmount": 10}},
            ],
        }
    }
    assert owner_deltas(tx, DECU) == {MINT: 5}


def test_copy_test_endpoint_and_dashboard_line():
    payload = {"summary": [{"wallet": "Decu", "trades": 1}], "trades": []}
    server = DashboardServer(host="127.0.0.1", port=18794, get_copy_test=lambda: payload)
    server.start()
    try:
        body = None
        for _ in range(20):
            try:
                with urllib.request.urlopen("http://127.0.0.1:18794/api/copy-test", timeout=1) as response:
                    body = json.loads(response.read().decode())
                break
            except Exception:
                time.sleep(0.05)
        assert body == payload
    finally:
        server.stop()
    assert 'id="copy-test-body"' in DASHBOARD_HTML
    assert "separate $100 paper bucket" in DASHBOARD_HTML
