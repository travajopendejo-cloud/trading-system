"""Outbound downloads are counted, and the big Hyperliquid book is not fetched."""

from core.hyperliquid_desk import candle_start_ms
from core.live_prices import _mid_from_book
from core.outbound import note, read_http, report, reset
from meme_sniper.core.copy_feed import POLL_SECONDS


def test_downloaded_bytes_are_counted_by_host():
    reset()
    note("https://api.hyperliquid.xyz/info", 25000)
    note("https://api.hyperliquid.xyz/info", 1500)
    note("https://api.mainnet-beta.solana.com/", 1300)
    page = report()
    assert page["total_bytes"] == 27800
    assert page["total_count"] == 3
    assert page["hosts"][0]["host"] == "api.hyperliquid.xyz"
    assert page["hosts"][0]["bytes"] == 26500
    reset()


def test_downloads_ask_for_gzip(monkeypatch):
    seen = {}

    class Response:
        headers = {"Content-Encoding": ""}

        def read(self):
            return b'{"ok":true}'

        def geturl(self):
            return "https://example.test/info"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(request, timeout):
        seen["encoding"] = request.get_header("Accept-encoding")
        seen["timeout"] = timeout
        return Response()

    monkeypatch.setattr("core.outbound.urllib.request.urlopen", opener)
    import urllib.request

    body = read_http(urllib.request.Request("https://example.test/info"), 5)
    assert body == b'{"ok":true}'
    assert seen["encoding"] == "gzip"
    assert report()["total_bytes"] == len(b'{"ok":true}')
    reset()


def test_mids_come_from_the_top_of_book_not_the_full_list():
    assert _mid_from_book({"levels": [[{"px": "100"}], [{"px": "102"}]]}) == 101
    end = 1_000_000
    assert candle_start_ms([], end) == end - 240 * 3600 * 1000
    assert candle_start_ms([{"t": 50}], end) == 51


def test_copy_poll_waits_a_minute_and_the_desk_refreshes_marks_on_a_minute(monkeypatch):
    assert POLL_SECONDS >= 60
    import core.live_prices as prices

    calls = {"n": 0}

    def mids():
        calls["n"] += 1
        return {"BTC": 50000.0, "ETH": 1500.0, "SOL": 60.0, "HYPE": 60.0}

    monkeypatch.setattr(prices, "fetch_all_mids", mids)
    monkeypatch.setattr(prices, "fetch_fallback", lambda coin: None)
    prices._BOOK.clear()
    prices._FRESH.clear()
    prices._FETCHED_AT = 0
    prices.refresh()
    prices.refresh()
    assert calls["n"] == 1
    prices._FETCHED_AT = 0
    prices.refresh()
    assert calls["n"] == 2
    prices._BOOK.clear()
