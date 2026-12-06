"""Paper insider clusters stay out of the crypto account."""

from datetime import date, datetime, timedelta, timezone

import pytest

from core.config import load_global_config
from core.dashboard import DASHBOARD_HTML
from core.insider_cluster import (
    FALLBACK_AGENT,
    InsiderBook,
    entry_day_for,
    find_clusters,
    load_insider_config,
    parse_form4,
    rank_clusters,
    resolve_user_agent,
    scheduled_exit,
    sec_request,
)
from core.orchestrator import Orchestrator
from core.risk import RiskManager
from core.state_store import StateStore
from core.stock_benchmark import is_trading_day

MONDAY = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)  # 10:00 Eastern
TUESDAY = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)
SATURDAY = datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc)
NEXT_MONDAY = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
SUNDAY = datetime(2026, 12, 6, 16, 0, tzinfo=timezone.utc)


def _form(*, symbol="NVDA", owner="119", name="Ada", code="P", officer="1", director="1",
          title="Chief Executive Officer", security="Common Stock", plan=None,
          traded="2026-12-04", shares="100", price="200"):
    extra = ""
    notes = ""
    if plan == "flag":
        extra = "<aff10b5One>1</aff10b5One>"
    elif plan == "note":
        extra = '<footnoteId id="F1"/>'
        notes = "<footnotes><footnote id='F1'>Sold under a 10b5-1 trading plan.</footnote></footnotes>"
    return f"""<?xml version="1.0"?>
<ownershipDocument>
  <documentType>4</documentType>
  <issuer><issuerCik>0001045810</issuerCik><issuerName>NVIDIA</issuerName>
    <issuerTradingSymbol>{symbol}</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>{owner}</rptOwnerCik><rptOwnerName>{name}</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>{director}</isDirector><isOfficer>{officer}</isOfficer>
      <isTenPercentOwner>1</isTenPercentOwner><officerTitle>{title}</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>{security}</value></securityTitle>
      <transactionDate><value>{traded}</value></transactionDate>
      <transactionCoding><transactionCode>{code}</transactionCode>{extra}</transactionCoding>
      <transactionAmounts>
        <transactionShares><value>{shares}</value></transactionShares>
        <transactionPricePerShare><value>{price}</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
  {notes}
</ownershipDocument>"""


def _buy(**overrides):
    row = {
        "accession": "0000000001-26-000001",
        "issuer_cik": "1",
        "symbol": "NVDA",
        "issuer_name": "NVIDIA",
        "insider_cik": "10",
        "insider_name": "Ada",
        "title": "Chief Executive Officer",
        "is_officer": True,
        "is_director": True,
        "transaction_date": "2026-12-07",
        "filed_at": "2026-12-07T13:00:00Z",
        "shares": 100,
        "price": 200,
        "dollars": 20000,
    }
    row.update(overrides)
    return row


def _book(store, **kwargs):
    kwargs.setdefault("min_interval", 0)
    kwargs.setdefault("http", lambda url: (_ for _ in ()).throw(AssertionError(url)))
    return InsiderBook(lambda: store, **kwargs)


def _prices(as_of, price=20.0, exchange="NasdaqGS", calls=None):
    def fetch(symbols):
        if calls is not None:
            calls.append(list(symbols))
        return {symbol: {"price": price, "as_of": as_of, "exchange": exchange} for symbol in symbols}

    return fetch


def test_form4_keeps_officer_purchases_and_drops_plans_and_holders():
    parsed = parse_form4(_form())
    assert parsed["rejected"] is None
    assert parsed["is_officer"] is True
    assert parsed["purchases"][0]["dollars"] == pytest.approx(20000)
    assert parse_form4(_form(plan="flag"))["purchases"] == []
    assert parse_form4(_form(plan="note"))["purchases"] == []
    assert parse_form4(_form(officer="0", director="0", title=""))["rejected"] == "not an officer or director"
    assert parse_form4(_form(code="S"))["purchases"] == []
    assert parse_form4(_form(security="Series A Preferred Stock"))["purchases"] == []
    derivative = _form().replace(
        "<nonDerivativeTable>",
        "<derivativeTable><derivativeTransaction><transactionCoding><transactionCode>P</transactionCode></transactionCoding></derivativeTransaction></derivativeTable><nonDerivativeTable>",
    )
    # The empty non-derivative table still produces no purchase; the derivative row is ignored.
    assert parse_form4(derivative.replace(
        """<nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-12-04</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>100</value></transactionShares>
        <transactionPricePerShare><value>200</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
    </nonDerivativeTransaction>""",
        "",
    ))["purchases"] == []


def test_clusters_are_same_day_or_consecutive_and_skip_routine_buyers():
    same = find_clusters([
        _buy(),
        _buy(accession="b", insider_cik="11", insider_name="Bea", title="Director", filed_at="2026-12-07T13:05:00Z"),
    ])
    assert same[0]["multi_day"] is False
    assert same[0]["ceo_cfo"] is True
    gap = find_clusters([
        _buy(transaction_date="2026-12-07"),
        _buy(accession="b", insider_cik="11", transaction_date="2026-12-09", filed_at="2026-12-09T13:00:00Z"),
    ])
    assert gap == []
    multi = find_clusters([
        _buy(transaction_date="2026-12-04", filed_at="2026-12-04T21:00:00Z"),
        _buy(accession="b", insider_cik="11", insider_name="Bea", title="Director",
             transaction_date="2026-12-07", filed_at="2026-12-07T13:00:00Z"),
    ])
    assert multi[0]["multi_day"] is True
    assert find_clusters([
        _buy(dollars=4000),
        _buy(accession="b", insider_cik="11", dollars=4000),
    ]) == []
    history = []
    for year in (2023, 2024, 2025, 2026):
        history.append(_buy(
            accession=f"a{year}", insider_cik="10", transaction_date=f"{year}-12-04",
            filed_at=f"{year}-12-04T21:00:00Z",
        ))
    history.append(_buy(
        accession="b2026", insider_cik="11", insider_name="Bea", title="Director",
        transaction_date="2026-12-04", filed_at="2026-12-04T22:00:00Z",
    ))
    assert find_clusters(history) == []
    thin = [row for row in history if row["accession"] != "a2023"]
    assert {cik for cik in find_clusters(thin)[0]["insider_ciks"]} == {"10", "11"}
    ranked = rank_clusters([
        {"multi_day": False, "ceo_cfo": True, "dollars": 80000},
        {"multi_day": True, "ceo_cfo": False, "dollars": 15000},
        {"multi_day": True, "ceo_cfo": True, "dollars": 12000},
    ])
    assert [row["dollars"] for row in ranked] == [12000, 15000, 80000]


def test_hold_is_twenty_one_trading_sessions():
    entry = date(2026, 12, 7)
    exit_day = scheduled_exit(entry, 21)
    count = 0
    cursor = entry
    while cursor <= exit_day:
        if is_trading_day(cursor):
            count += 1
        cursor += timedelta(days=1)
    assert count == 21
    assert is_trading_day(date(2026, 12, 25)) is False
    assert entry_day_for("2026-12-07T13:00:00Z") == date(2026, 12, 7)
    assert entry_day_for("2026-12-07T15:30:00Z") == date(2026, 12, 8)


def _atom(rows):
    parts = ['<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">']
    for accession, cik, updated in rows:
        parts.append(
            f"<entry><link href='https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{accession}-index.htm'/>"
            f"<id>urn:tag:sec.gov,2008:accession-number={accession}</id>"
            f"<updated>{updated}</updated><category term='4'/></entry>"
        )
    parts.append("</feed>")
    return "".join(parts).encode()


def _submission(xml: str) -> bytes:
    return f"<SEC-DOCUMENT><XML>\n{xml}\n</XML></SEC-DOCUMENT>".encode()


def test_filings_are_deduped_and_weekends_do_not_download():
    accession = "0001234567-26-000010"
    other = "0001234567-26-000011"
    feed = _atom([
        (accession, "1234567", "2026-12-07T15:00:00-05:00"),
        (other, "1234567", "2026-12-07T15:05:00-05:00"),
    ])
    xml = _form()
    calls = []

    def http(url):
        calls.append(url)
        if "browse-edgar" in url:
            return feed
        return _submission(xml)

    store = StateStore.local()
    book = _book(store, http=http, byte_cap=10_000_000)
    assert book.poll(SUNDAY) is None
    assert calls == []
    book.poll(MONDAY)
    book.poll(datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc))
    txts = [url for url in calls if url.endswith(".txt")]
    assert len(txts) == 2
    assert len({row["accession"] for row in book.purchases}) == 2
    assert len(book.purchases) == 2


def test_daily_byte_cap_pauses_further_sec_fetches():
    accession = "0001234567-26-000021"
    other = "0001234567-26-000022"
    feed = _atom([
        (accession, "1234567", "2026-12-07T15:00:00-05:00"),
        (other, "1234567", "2026-12-07T15:05:00-05:00"),
    ])
    body = b"y" * 400
    calls = []

    def http(url):
        calls.append(url)
        if "browse-edgar" in url:
            return feed
        return body

    store = StateStore.local()
    book = _book(store, http=http, byte_cap=len(feed) + len(body))
    book.poll(MONDAY)
    assert len([url for url in calls if url.endswith(".txt")]) == 1
    page = book.status(MONDAY)
    assert page["sec_paused"] is True
    assert page["sec_bytes_today"] == len(feed) + len(body)
    stalled = len(calls)
    book.poll(datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc))
    assert len(calls) == stalled


def test_daily_index_is_a_second_source_after_the_close():
    accession = "0001234567-26-000031"
    index = (
        "Form Type|Company Name|CIK|Date Filed|File Name\n"
        f"4|EXAMPLE|0001234567|20261207|edgar/data/1234567/{accession}.txt\n"
    ).encode()
    calls = []

    def http(url):
        calls.append(url)
        if url.endswith(".idx"):
            return index
        return _submission(_form(symbol="AMD"))

    store = StateStore.local()
    book = _book(store, http=http)
    book.sec = {
        "day": "2026-12-07", "bytes": 0, "requests": 0, "atom_polls": 2,
        "index_done": False, "paused": False,
    }
    book._save()
    book.poll(datetime(2026, 12, 8, 3, 45, tzinfo=timezone.utc))  # 22:45 Eastern on the 7th
    assert any(url.endswith(".idx") for url in calls)
    assert not any("browse-edgar" in url for url in calls)
    assert book.purchases[0]["symbol"] == "AMD"
    book.poll(datetime(2026, 12, 8, 4, 0, tzinfo=timezone.utc))
    assert len([url for url in calls if url.endswith(".txt")]) == 1


def test_sec_user_agent_comes_from_the_environment(monkeypatch, caplog):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with caplog.at_level(30, logger="core.insider_cluster"):
        request = sec_request("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4")
        assert resolve_user_agent() == FALLBACK_AGENT
    assert request.get_header("User-agent") == "trading-system-paper research bmmkdg1k@mail.grokbot.com"
    assert not any("SEC_USER_AGENT" in record.message for record in caplog.records)
    monkeypatch.setenv("SEC_USER_AGENT", "Paper Desk desk@example.com")
    assert sec_request("https://www.sec.gov/").get_header("User-agent") == "Paper Desk desk@example.com"
    assert load_insider_config()["requests_per_second"] == 2
    assert load_insider_config()["cost"] == pytest.approx(0.0015)


def test_entry_waits_for_the_next_session_and_does_not_repeat(monkeypatch):
    slept = []
    monkeypatch.setattr("core.insider_cluster.time.monotonic", lambda: 1000.0)
    store = StateStore.local()
    calls = []
    as_of = int(MONDAY.timestamp())
    book = _book(store, fetch_quotes=_prices(as_of, calls=calls), sleep=slept.append, min_interval=0.5, hold_days=21)
    book.purchases = [
        _buy(filed_at="2026-12-07T13:00:00Z"),
        _buy(accession="b", insider_cik="11", insider_name="Bea", title="Director", filed_at="2026-12-07T13:05:00Z"),
    ]
    book._save()
    book.tick(SUNDAY)
    assert book.positions == []
    assert calls == []
    book.tick(MONDAY)
    assert len(book.positions) == 1
    assert book.positions[0]["spent"] == 1000
    assert book.positions[0]["shares"] == pytest.approx(1000 / (20 * (1 + 0.0015)))
    assert book.cash == 9000
    book.tick(MONDAY)
    restarted = _book(store, fetch_quotes=_prices(as_of), hold_days=21)
    restarted.tick(MONDAY)
    assert len(restarted.positions) == 1
    assert restarted.cash == 9000
    # Throttle is exercised on the SEC path, not the price path.
    throttled = []

    def http(url):
        return _atom([("0001234567-26-000041", "1234567", "2026-12-07T15:00:00-05:00")]) if "browse-edgar" in url else _submission(_form())

    _book(StateStore.local(), http=http, sleep=throttled.append, min_interval=0.5).poll(MONDAY)
    assert throttled and throttled[0] == pytest.approx(0.5, abs=0.05)


def test_no_weekend_or_stale_fill_and_exit_after_the_hold():
    store = StateStore.local()
    state = {"as_of": int(MONDAY.timestamp()), "price": 20.0}
    calls = []

    def fetch(symbols):
        calls.append(list(symbols))
        return {symbol: {"price": state["price"], "as_of": state["as_of"], "exchange": "NYSE"} for symbol in symbols}

    book = _book(store, fetch_quotes=fetch, hold_days=2)
    book.purchases = [
        _buy(filed_at="2026-12-07T15:30:00Z"),
        _buy(accession="b", insider_cik="11", insider_name="Bea", title="Director", filed_at="2026-12-07T15:35:00Z"),
    ]
    book._save()
    stale = int(datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc).timestamp())
    state["as_of"] = stale
    book.tick(TUESDAY)
    assert book.positions == []
    state["as_of"] = int(TUESDAY.timestamp())
    book.quotes = {}
    book._save()
    book.tick(TUESDAY)
    assert len(book.positions) == 1
    assert book.positions[0]["exit_on"] == "2026-12-09"
    state["as_of"] = stale
    state["price"] = 22
    book.tick(datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc))
    assert len(book.positions) == 1
    calls.clear()
    book.tick(SATURDAY)
    assert calls == []
    assert len(book.positions) == 1
    state["as_of"] = int(NEXT_MONDAY.timestamp())
    book.tick(NEXT_MONDAY)
    assert book.positions == []
    assert book.closed[0]["pnl"] > 0
    page = book.status(NEXT_MONDAY)
    assert page["win_rate_pct"] == 100.0
    assert page["spy_return_pct"] == pytest.approx(10.0, abs=0.1)


def test_a_full_book_keeps_the_better_cluster_and_logs_the_rest():
    store = StateStore.local()
    as_of = int(MONDAY.timestamp())
    book = _book(store, fetch_quotes=_prices(as_of, exchange="NasdaqGS"), max_positions=1)
    book.purchases = [
        _buy(issuer_cik="1", symbol="MULTI", transaction_date="2026-12-04", filed_at="2026-12-04T21:00:00Z"),
        _buy(accession="b", issuer_cik="1", symbol="MULTI", insider_cik="11", insider_name="Bea", title="Director",
             transaction_date="2026-12-07", filed_at="2026-12-07T13:00:00Z"),
        _buy(accession="c", issuer_cik="2", symbol="SAME", insider_cik="12", insider_name="Cy", title="Director",
             dollars=90000, filed_at="2026-12-07T12:30:00Z"),
        _buy(accession="d", issuer_cik="2", symbol="SAME", insider_cik="13", insider_name="Dee", title="Director",
             dollars=90000, filed_at="2026-12-07T12:40:00Z"),
    ]
    book._save()
    book.tick(MONDAY)
    assert [row["symbol"] for row in book.positions] == ["MULTI"]
    skipped = [row for row in book.signals if row["status"] == "skipped"]
    assert skipped[0]["symbol"] == "SAME"
    assert skipped[0]["skip_reason"] == "book full"
    assert book.status(MONDAY)["skipped_full"] == 1


def _pair(store, fetch):
    book = _book(store, fetch_quotes=fetch)
    book.purchases = [
        _buy(),
        _buy(accession="b", insider_cik="11", insider_name="Bea", title="Director", filed_at="2026-12-07T13:05:00Z"),
    ]
    book._save()
    book.tick(MONDAY)
    return book


def test_otc_cheap_and_missing_prices_are_skipped():
    as_of = int(MONDAY.timestamp())
    cheap = _pair(StateStore.local(), lambda symbols: {
        symbol: {"price": 4.0, "as_of": as_of, "exchange": "NasdaqGS"} for symbol in symbols
    })
    assert cheap.positions == []
    assert cheap.signals[0]["skip_reason"] == "price under $5"
    otc = _pair(StateStore.local(), lambda symbols: {
        symbol: {"price": 12.0, "as_of": as_of, "exchange": "OTC Markets"} for symbol in symbols
    })
    assert otc.positions == []
    assert otc.signals[0]["skip_reason"] == "not a US listed exchange"
    missing = _pair(StateStore.local(), lambda symbols: {"NVDA": {"missing": True}, "SPY": {"price": 500, "as_of": as_of, "exchange": "NYSE"}})
    assert missing.positions == []
    assert missing.signals[0]["skip_reason"] == "no Yahoo price"


def test_insider_pot_does_not_change_crypto_equity(monkeypatch):
    monkeypatch.setattr("core.insider_cluster.fetch_charts", lambda symbols: {})
    monkeypatch.setattr("core.orchestrator.live_quote", lambda symbol: {"price": 50_000, "stale": False})
    monkeypatch.setattr("core.orchestrator.cached_quote", lambda symbol: {"price": 50_000, "stale": False})
    config = load_global_config("config/global.yaml")
    orchestrator = Orchestrator(config)
    orchestrator.risk = RiskManager(initial_equity=10_000)
    orchestrator.insider.fetch_quotes = lambda symbols: {}
    orchestrator.insider.cash = 8000
    orchestrator.insider.started_at = "2026-12-07T15:00:00Z"
    orchestrator.insider.positions = [{
        "signal_id": "x",
        "symbol": "NVDA",
        "insiders": ["Ada (CEO/CFO)"],
        "entry_price": 20,
        "fill_price": 20.03,
        "shares": 50,
        "spent": 1000,
        "entry_date": "2026-12-07",
        "exit_on": "2027-06-01",
    }]
    orchestrator.insider._save()
    page = orchestrator.get_status()
    assert page["equity"] == pytest.approx(10_000)
    assert orchestrator.risk.halted is False
    assert orchestrator.guard.peak == pytest.approx(10_000)
    assert page["insider"]["open_count"] == 1
    assert page["insider"]["cash"] == 8000
    assert page["insider"]["equity"] == pytest.approx(9000)
    assert page["stocks"]["tickers"] == ["NBIS", "CRWV", "NVDA", "AMD", "GOOGL", "UBER"]
    assert "insider-body" in DASHBOARD_HTML
    assert "OpenInsider" not in DASHBOARD_HTML
