"""Paper copy pots. Mocked fills only. They must not move the main account."""

from __future__ import annotations

import pytest

from core.config import load_global_config
from core.copy_pot import (
    CRYPTO_A_WALLET,
    CRYPTO_B_WALLET,
    STOCK_WALLET,
    CopyPot,
    CopyPots,
    is_crypto_perp,
    is_stock_perp,
    load_copy_pots,
    scale_factor,
)
from core.orchestrator import Orchestrator
from core.state_store import StateStore


def _config(**overrides):
    config = {
        "wallet": "0xccf135ab352d561a15eb7be2a243cc4fcb7f0ab1",
        "dex": "xyz",
        "pot_usd": 1000.0,
        "fixed_scale": None,
        "max_leverage": 5.0,
        "name_cap_pct": 0.20,
        "max_drawdown_pct": 0.30,
        "taker_fee": 0.00045,
    }
    config.update(overrides)
    return config


def _fill(coin, side, price, size, tid, when=1_000, direction=None, start=None):
    row = {
        "coin": coin,
        "side": side,
        "px": str(price),
        "sz": str(size),
        "time": when,
        "hash": "0xabc",
        "tid": tid,
    }
    if direction is not None:
        row["dir"] = direction
    if start is not None:
        row["startPosition"] = str(start)
    return row


def _crypto(pot_id, **overrides):
    config = _config(
        id=pot_id,
        label=pot_id,
        wallet=CRYPTO_A_WALLET if pot_id == "crypto-a" else CRYPTO_B_WALLET,
        dex="",
        market="crypto",
        blob=f"copy_pot_{pot_id}",
    )
    config.update(overrides)
    return config


def _pot(store=None, **overrides):
    pot = CopyPot(lambda: store or StateStore.local(), _config(**overrides))
    pot.started_at_ms = 0
    pot._loaded = True
    return pot


def test_equity_matches_the_copied_fills_to_the_cent():
    pot = _pot()
    pot.ingest(
        [
            _fill("xyz:NVDA", "B", 100, 1, 1),
            _fill("xyz:NVDA", "A", 110, 0.4, 2),
        ],
        1000,
        {"xyz:NVDA": 130},
    )
    replay = pot.budget + sum(row["realized"] for row in pot.fills) - sum(row["fee"] for row in pot.fills) + pot.unrealized()
    assert pot.equity() == pytest.approx(replay, abs=0.001)
    assert round(pot.equity(), 2) == round(replay, 2)
    # Still long 0.6 at 100, marked at 130.
    assert pot.unrealized() == pytest.approx(0.6 * 30, abs=0.001)
    assert pot.realized == pytest.approx(0.4 * 10, abs=0.001)
    assert pot.status()["recent_fills"][-1]["symbol"] == "NVDA"


def test_the_same_fill_is_copied_once_and_old_fills_are_ignored():
    pot = _pot()
    pot.started_at_ms = 5_000
    fill = _fill("xyz:MU", "B", 50, 2, 7, when=6_000)
    assert pot.ingest([fill, dict(fill), _fill("xyz:MU", "B", 50, 2, 8, when=1_000), _fill("BTC", "B", 50, 2, 9, when=6_000)], 1000) == 1
    assert pot.positions["xyz:MU"]["qty"] == pytest.approx(2)
    assert len(pot.fills) == 1
    assert is_stock_perp("xyz:SPCX")
    assert not is_stock_perp("BTC")


def test_leverage_and_one_name_are_capped():
    assert scale_factor(1000, 432_841.49, None) == pytest.approx(1000 / 432_841.49)
    assert scale_factor(1000, 432_841.49, 0.01) == 0.01

    named = _pot()
    named.ingest([_fill("xyz:NVDA", "B", 100, 100, 1)], 1000)
    # Scaled notional would be $10,000. One name stops at 20% of the $1,000 pot.
    assert abs(named.positions["xyz:NVDA"]["qty"]) * 100 == pytest.approx(200)

    levered = _pot(name_cap_pct=10)
    levered.ingest([_fill("xyz:NVDA", "B", 100, 100, 1)], 1000)
    # The name cap is loose, so the 5x book cap stops the fill at $5,000.
    assert abs(levered.positions["xyz:NVDA"]["qty"]) * 100 == pytest.approx(5000)


def test_a_thirty_percent_drawdown_blocks_new_copies_and_still_allows_closes():
    pot = _pot()
    pot.ingest(
        [
            _fill("xyz:AVGO", "B", 100, 2, 1),
            _fill("xyz:GOOGL", "B", 100, 2, 2),
        ],
        1000,
    )
    pot.marks["xyz:AVGO"] = 10
    pot.marks["xyz:GOOGL"] = 10
    assert pot.drawdown_pct() >= 30
    assert pot.brake_on()
    pot.ingest([_fill("xyz:SPCX", "B", 100, 2, 3)], 1000)
    assert "xyz:SPCX" not in pot.positions
    pot.ingest([_fill("xyz:AVGO", "A", 10, 2, 4)], 1000)
    assert "xyz:AVGO" not in pot.positions
    assert pot.equity() == pytest.approx(
        pot.budget + sum(row["realized"] for row in pot.fills) - sum(row["fee"] for row in pot.fills) + pot.unrealized(),
        abs=0.001,
    )


def test_the_main_account_does_not_move_when_the_copy_pot_trades():
    orchestrator = Orchestrator(load_global_config("config/global.yaml"))
    before = orchestrator.get_status()
    peak = orchestrator.guard.peak
    orchestrator.copy_pot.started_at_ms = 0
    orchestrator.copy_pot._loaded = True
    orchestrator.copy_pot.ingest([_fill("xyz:NVDA", "B", 100, 1, 1)], 100_000, {"xyz:NVDA": 110})
    crypto_a = orchestrator.copy_pots.get("crypto-a")
    crypto_b = orchestrator.copy_pots.get("crypto-b")
    crypto_a.started_at_ms = 0
    crypto_a._loaded = True
    crypto_b.started_at_ms = 0
    crypto_b._loaded = True
    crypto_a.ingest([_fill("BTC", "A", 100, 1, 11, direction="Open Short", start="0")], 1_000, {"BTC": 90})
    crypto_b.ingest([_fill("ETH", "B", 100, 1, 12, direction="Open Long", start="0")], 2_000, {"ETH": 110})
    after = orchestrator.get_status()
    assert after["equity"] == pytest.approx(before["equity"], abs=0.01)
    assert after["equity"] == pytest.approx(orchestrator.get_performance()["portfolio"]["equity"], abs=0.01)
    assert orchestrator.guard.peak == peak
    cards = {row["id"]: row for row in after["copy_pots"]}
    assert set(cards) == {"stocks", "crypto-a", "crypto-b"}
    card = cards["stocks"]
    assert card["budget"] == 1000
    assert card["equity"] != before["equity"]
    assert len(card["recent_fills"]) <= 5
    assert "fills" not in card
    assert "open_positions" not in card
    assert cards["crypto-a"]["equity"] != cards["crypto-b"]["equity"]
    assert cards["crypto-a"]["open_count"] == 1
    assert cards["crypto-b"]["open_count"] == 1
    full = {row["id"]: row for row in orchestrator.get_copy_pot()["pots"]}
    assert len(full["stocks"]["fills"]) == 1
    assert len(full["crypto-a"]["fills"]) == 1
    assert crypto_a.positions["BTC"]["qty"] < 0
    assert "BTC" not in crypto_b.positions
    assert "ETH" not in crypto_a.positions
    assert "xyz:NVDA" not in crypto_a.positions


def _replay(pot):
    return pot.budget + sum(row["realized"] for row in pot.fills) - sum(row["fee"] for row in pot.fills) + pot.unrealized()


def _assert_cents(pot):
    replay = _replay(pot)
    assert pot.equity() == pytest.approx(replay, abs=0.001)
    assert round(pot.equity(), 2) == round(replay, 2)


def test_config_lists_the_stock_pot_and_two_crypto_pots():
    pots = {row["id"]: row for row in load_copy_pots()}
    assert set(pots) == {"stocks", "crypto-a", "crypto-b"}
    assert pots["stocks"]["wallet"] == STOCK_WALLET
    assert pots["stocks"]["dex"] == "xyz"
    assert pots["stocks"]["market"] == "stock"
    assert pots["stocks"]["blob"] == "copy_pot"
    assert pots["crypto-a"]["wallet"] == CRYPTO_A_WALLET
    assert pots["crypto-b"]["wallet"] == CRYPTO_B_WALLET
    assert pots["crypto-a"]["market"] == "crypto"
    assert pots["crypto-b"]["market"] == "crypto"
    assert pots["crypto-a"]["dex"] == ""
    assert pots["crypto-b"]["dex"] == ""
    assert len({row["blob"] for row in pots.values()}) == 3
    for row in pots.values():
        assert row["pot_usd"] == 1000
        assert row["max_leverage"] == 5
        assert row["name_cap_pct"] == pytest.approx(0.2)
        assert row["max_drawdown_pct"] == pytest.approx(0.3)
        assert row["taker_fee"] == pytest.approx(0.00045)
        assert row["fixed_scale"] is None
    assert is_crypto_perp("BTC")
    assert is_crypto_perp("kPEPE")
    assert not is_crypto_perp("xyz:NVDA")
    assert not is_crypto_perp("@107")
    assert not is_stock_perp("BTC")


def test_each_crypto_pot_reconciles_and_skips_a_close_it_does_not_hold():
    for pot_id in ("crypto-a", "crypto-b"):
        pot = CopyPot(lambda: StateStore.local(), _crypto(pot_id))
        pot.started_at_ms = 0
        pot._loaded = True
        copied = pot.ingest(
            [
                _fill("ETH", "B", 100, 10, 1, direction="Close Short", start="-10"),
                _fill("xyz:NVDA", "B", 100, 1, 2, direction="Open Long", start="0"),
                _fill("@107", "B", 1, 1, 3, direction="Buy", start="0"),
                _fill("BTC", "B", 100, 1, 4, direction="Open Long", start="0"),
                _fill("BTC", "A", 110, 0.4, 5, direction="Close Long", start="1"),
            ],
            1000,
            {"BTC": 130},
        )
        assert copied == 2
        assert pot.positions["BTC"]["qty"] == pytest.approx(0.6)
        assert pot.unrealized() == pytest.approx(0.6 * 30, abs=0.001)
        assert pot.realized == pytest.approx(0.4 * 10, abs=0.001)
        assert "ETH" not in pot.positions
        assert "xyz:NVDA" not in pot.positions
        _assert_cents(pot)
        assert pot.status()["open_count"] == 1
        assert "fills" not in pot.status()


def test_a_close_larger_than_our_size_never_flips_the_pot():
    pot = CopyPot(lambda: StateStore.local(), _crypto("crypto-a"))
    pot.started_at_ms = 0
    pot._loaded = True
    pot.ingest([_fill("BTC", "B", 100, 1, 1, direction="Open Long", start="0")], 1000)
    pot.ingest([_fill("BTC", "A", 110, 50, 2, direction="Long > Short", start="1")], 1000)
    assert "BTC" not in pot.positions
    assert pot.realized == pytest.approx(10, abs=0.001)
    assert pot.fees == pytest.approx(100 * 0.00045 + 110 * 0.00045, abs=0.001)
    pot.ingest([_fill("ETH", "B", 50, 20, 3, direction="Close Short", start="-20")], 1000)
    assert pot.positions == {}
    pot.ingest([_fill("SOL", "B", 20, 1, 4, direction="Open Long", start="0")], 1000)
    held = pot.positions["SOL"]["qty"]
    pot.ingest([_fill("SOL", "B", 20, 5, 5, direction="Close Short", start="-5")], 1000)
    assert pot.positions["SOL"]["qty"] == pytest.approx(held)
    _assert_cents(pot)

    stock = _pot()
    stock.ingest([_fill("xyz:NVDA", "B", 100, 1, 1)], 1000)
    stock.ingest([_fill("xyz:NVDA", "A", 110, 5, 2, direction="Close Long", start="1")], 1000)
    assert "xyz:NVDA" not in stock.positions
    assert stock.realized == pytest.approx(10, abs=0.001)
    _assert_cents(stock)


def test_crypto_caps_brake_and_dedupe_do_not_cross_pots():
    named = CopyPot(lambda: StateStore.local(), _crypto("crypto-a"))
    named.started_at_ms = 0
    named._loaded = True
    named.ingest([_fill("BTC", "B", 100, 100, 1, direction="Open Long", start="0")], 1000)
    assert abs(named.positions["BTC"]["qty"]) * 100 == pytest.approx(200)
    named.ingest([_fill("BTC", "B", 100, 100, 1, direction="Open Long", start="0")], 1000)
    assert abs(named.positions["BTC"]["qty"]) * 100 == pytest.approx(200)

    levered = CopyPot(lambda: StateStore.local(), _crypto("crypto-a", name_cap_pct=10))
    levered.started_at_ms = 0
    levered._loaded = True
    levered.ingest([_fill("BTC", "B", 100, 100, 1, direction="Open Long", start="0")], 1000)
    assert abs(levered.positions["BTC"]["qty"]) * 100 == pytest.approx(5000)

    halted = CopyPot(lambda: StateStore.local(), _crypto("crypto-a"))
    other = CopyPot(lambda: StateStore.local(), _crypto("crypto-b"))
    halted.started_at_ms = 0
    halted._loaded = True
    other.started_at_ms = 0
    other._loaded = True
    halted.ingest(
        [
            _fill("BTC", "B", 100, 2, 1, direction="Open Long", start="0"),
            _fill("ETH", "B", 100, 2, 2, direction="Open Long", start="0"),
        ],
        1000,
    )
    halted.marks["BTC"] = 10
    halted.marks["ETH"] = 10
    assert halted.brake_on()
    halted.ingest([_fill("SOL", "B", 100, 2, 3, direction="Open Long", start="0")], 1000)
    assert "SOL" not in halted.positions
    halted.ingest([_fill("BTC", "A", 10, 2, 4, direction="Close Long", start="2")], 1000)
    assert "BTC" not in halted.positions
    other.ingest([_fill("SOL", "B", 100, 1, 3, direction="Open Long", start="0")], 1000)
    assert other.positions["SOL"]["qty"] == pytest.approx(1)
    assert not other.brake_on()
    _assert_cents(halted)
    _assert_cents(other)


def test_the_stock_ledger_loads_from_its_old_blob():
    store = StateStore.local()
    store.save_blob(
        "copy_pot",
        {
            "paper": True,
            "realized": 12.5,
            "fees": 0.25,
            "peak": 1100,
            "started_at_ms": 123456,
            "wallet_account_value": 400000,
            "scale": 0.0025,
            "marks": {"xyz:NVDA": 100},
            "positions": {"xyz:NVDA": {"qty": 1.5, "entry": 90}},
            "fills": [
                {
                    "key": "h:1",
                    "coin": "xyz:NVDA",
                    "symbol": "NVDA",
                    "realized": 12.5,
                    "fee": 0.25,
                    "side": "sell",
                    "qty": 1,
                    "price": 100,
                }
            ],
            "seen": ["h:1"],
        },
    )
    book = CopyPots(lambda: store)
    stock = book.get("stocks")
    assert stock is not None and stock.blob == "copy_pot"
    stock.load()
    assert stock.realized == 12.5
    assert stock.fees == 0.25
    assert stock.peak == 1100
    assert stock.started_at_ms == 123456
    assert stock.scale == pytest.approx(0.0025)
    assert stock.positions["xyz:NVDA"]["qty"] == pytest.approx(1.5)
    assert stock.positions["xyz:NVDA"]["entry"] == pytest.approx(90)
    assert stock.fills[0]["key"] == "h:1"
    assert stock.seen == ["h:1"]
    _assert_cents(stock)
    crypto = book.get("crypto-a")
    assert crypto is not None
    crypto.load()
    assert crypto.realized == 0
    assert crypto.positions == {}
    assert crypto.started_at_ms is None
    crypto.started_at_ms = 9
    crypto.save()
    reloaded = CopyPots(lambda: store).get("stocks")
    assert reloaded is not None
    reloaded.load()
    assert reloaded.fills[0]["realized"] == 12.5
    assert reloaded.positions["xyz:NVDA"]["qty"] == pytest.approx(1.5)
    assert reloaded.peak == 1100


def test_the_first_tick_does_not_backfill_and_crypto_pots_share_mids():
    mids: list[str] = []
    wallets: list[tuple[str, str, int]] = []

    def fetch_mids(dex):
        mids.append(dex)
        return {"BTC": 100.0, "xyz:NVDA": 50.0}

    def fetch_wallet(wallet, dex, start):
        wallets.append((wallet, dex, int(start)))
        if wallet == CRYPTO_A_WALLET:
            raise RuntimeError("down")
        return 1000.0, [_fill("BTC", "B", 100, 1, 7, when=start + 1, direction="Open Long", start="0")]

    store = StateStore.local()
    book = CopyPots(lambda: store, fetch_mids=fetch_mids, fetch_wallet=fetch_wallet)
    stock = book.get("stocks")
    assert stock is not None
    stock.started_at_ms = 50
    stock._loaded = True
    book.tick(now_ms=1_000)
    assert [row[0] for row in wallets] == [STOCK_WALLET]
    assert mids == ["xyz"]
    assert book.get("crypto-a").started_at_ms == 1_000
    assert book.get("crypto-b").started_at_ms == 1_000
    book.tick(now_ms=2_000)
    assert mids.count("") == 1
    assert mids.count("xyz") == 2
    assert [row[0] for row in wallets] == [STOCK_WALLET, STOCK_WALLET, CRYPTO_A_WALLET, CRYPTO_B_WALLET]
    assert book.get("crypto-a").last_error == "down"
    assert book.get("crypto-a").positions == {}
    assert book.get("crypto-b").positions["BTC"]["qty"] == pytest.approx(1)
    assert "BTC" not in stock.positions
