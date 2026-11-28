import dataclasses
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import requests

from engine.ledger import Ledger, OrderRequest
from engine.schedule import slots
from engine.strategy import StateStore, _decode
from llm.client import LLMClient
from llm.errors import LLMTimeoutError
from marketdata.base import MarketDataError, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar
from marketdata.congress import store as store_module
from marketdata.congress.base import (
    PAPER,
    PARSE_ERROR,
    PARSED,
    Blocked,
    CongressDataError,
    Filing,
    FilingResult,
    Transaction,
)
from marketdata.congress.house import HouseClerkSource
from marketdata.congress.store import CongressStore
from strategies.congress import CongressMirror
from tests.llm_fakes import KEYS, FakeSession
from tests.llm_fakes import models as fake_models
from tests.runner_fakes import (
    ROOT,
    SEASON,
    FakeClock,
    FreshQuotes,
    dump,
    make_db,
    make_runner,
)
from worker import Worker

C = "congress"
D = Decimal
SOURCE = "house_clerk"
FLAT = dataclasses.replace(SEASON, slippage_bps={"stock": 0, "crypto": 25})  # fill price = quote price
PICK = datetime(2027, 1, 4, 9, 30, tzinfo=NEW_YORK)  # the first trading day of January
MIRROR = datetime(2027, 1, 4, 9, 35, tzinfo=NEW_YORK)
ONE_MINUTE = timedelta(minutes=1)
LEDGER_TABLES = ("cash", "positions", "orders", "fills", "cash_journal", "strategy_state")
EXPECTED_PROMPT = ROOT / "tests" / "fixtures" / "congress" / "pick_prompt.txt"


def day_after(at, days):
    """The same New York wall time `days` trading days later."""
    calendar = MarketCalendar()
    d = at.date()
    for _ in range(days):
        d += timedelta(days=1)
        while not calendar.is_trading_day(d):
            d += timedelta(days=1)
    return datetime.combine(d, at.timetz())


# ---- fakes ----

class Source:
    """A DisclosureSource from lists: `index` of Filings, `results` doc id -> FilingResult or exception."""

    name = SOURCE

    def __init__(self):
        self.index = []
        self.results = {}
        self.index_error = None
        self.fetched = []

    def filings(self, year):
        if self.index_error is not None:
            raise self.index_error
        return [f for f in self.index if f.year == year]

    def transactions(self, filing):
        self.fetched.append(filing.doc_id)
        result = self.results[filing.doc_id]
        if isinstance(result, Exception):
            raise result
        return result


class Market(FreshQuotes):
    """Quotes stamped with the clock's time minus `ages[symbol]`; calls counted."""

    def __init__(self, clock, prices):
        super().__init__(clock, prices)
        self.ages = {}
        self.quote_calls = []
        self.down = False

    def latest_quotes(self, symbols, asset_class):
        self.quote_calls.append(tuple(symbols))
        if self.down:
            raise MarketDataError("quotes down")
        return {s: Quote(s, asset_class, D(self.prices[s]), None, None,
                         self.clock() - self.ages.get(s, timedelta(0)), "fake")
                for s in symbols if s in self.prices}


def filing(doc_id, filed, last="Doe", first="Jane", district="CA01", suffix=None):
    return Filing(SOURCE, doc_id, "house", first, last, suffix, district, filed, filed.year)


def tx(row, ticker, kind="purchase", traded=date(2026, 12, 1), asset="ST", owner=None, low=1001, high=15000,
       status="New"):
    return Transaction(row, owner, f"{ticker or 'Some'} asset", ticker, asset, kind, traded, traded, low, high,
                       status, None)


DOE = {"source": SOURCE, "state_district": "CA01", "last_name": "Doe", "name": "Jane Doe", "reason": None}
ROE = {"source": SOURCE, "state_district": "TX07", "last_name": "Roe", "name": "Rick Roe", "reason": None}


def roe(doc_id, filed):
    return filing(doc_id, filed, last="Roe", first="Rick", district="TX07")


class Setup:
    def __init__(self, tmp_path, replies=(), season=FLAT, prices=None, now=MIRROR + ONE_MINUTE):
        self.db = make_db(tmp_path, season)
        self.season = season
        self.clock = FakeClock(now)
        self.data = Market(self.clock, prices or {"AAPL": "100.00", "MSFT": "100.00", "NVDA": "100.00"})
        self.source = Source()
        self.store = CongressStore(tmp_path / "congress" / "congress.db")
        self.session = FakeSession(*replies)
        self.client = LLMClient(fake_models(tmp_path), keys=KEYS, session=self.session)
        self.strategy = CongressMirror(self.source, self.store)
        self.runner = make_runner(self.db, [self.strategy], self.clock, self.data, season, lambda: self.client)

    def publish(self, f, *rows, status=PARSED):
        """Put a filing in the source's index, with its rows."""
        self.source.index.append(f)
        self.source.results[f.doc_id] = FilingResult(status, tuple(rows))

    def run(self, schedule, slot_at, late=ONE_MINUTE):
        self.clock.now = slot_at + late
        return self.runner.run_slot(C, schedule, slot_at)

    def mirror(self, slot_at=MIRROR):
        return self.run("mirror", slot_at)

    def follow(self, member=DOE, month="2027-01"):
        self.set_state("member", member)
        self.set_state("pick_month", month)

    def ledger(self):
        return Ledger(self.db, self.season, MarketCalendar(), self.clock)

    def positions(self):
        led = self.ledger()
        try:
            return {p["symbol"]: p["quantity"] for p in led.positions(C)}
        finally:
            led.close()

    def fills(self):
        led = self.ledger()
        try:
            return led.fills(C)
        finally:
            led.close()

    def seed(self, symbol, quantity, price):
        """A holding bought outside the strategy (adopted at its average cost)."""
        self.data.prices.setdefault(symbol, price)
        led = self.ledger()
        try:
            result = led.submit(OrderRequest(C, f"seed:{symbol}", symbol, "stock", "buy", quantity=quantity),
                                Quote(symbol, "stock", D(price), None, None, self.clock(), "fake"))
            assert result.status == "filled"
        finally:
            led.close()

    def state(self, key):
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute("SELECT value FROM strategy_state WHERE competitor_id = ? AND key = ?",
                               (C, key)).fetchone()
        finally:
            conn.close()
        return None if row is None else _decode(json.loads(row[0]))

    def set_state(self, key, value):
        conn = sqlite3.connect(self.db)
        try:
            store = StateStore(conn, C, self.clock)
            store.set(key, value)
            store.write()
            conn.commit()
        finally:
            conn.close()

    def prompts(self):
        return [c["json"]["messages"][0]["content"] for c in self.session.calls]


def reply(member, reason="active trader"):
    return json.dumps({"member": member, "reason": reason})


def orders(result):
    return [(o["symbol"], o["side"], o["quantity"], o["notional_cents"], o["status"]) for o in result.orders]


def outcomes(result):
    return [(r["ticker"], r["outcome"]) for r in result.report["rows"]]


def refused(result):
    return [(r["seq"], r["reason"], json.loads(r["item"])) for r in result.rejections]


# ---- identity, schedules, construction ----

def test_identity_sizes_and_registration():
    from strategies import IMPLEMENTATIONS
    s = CongressMirror(Source(), CongressStore("/nonexistent/congress.db"))
    assert (s.id, s.slot) == ("congress", "picker")
    assert IMPLEMENTATIONS["congress"] is CongressMirror
    assert [(x.name, x.kind) for x in s.schedules] == [("pick", "monthly"), ("mirror", "market_days"),
                                                       ("checks", "market_interval")]
    assert CongressMirror.sizes(D("100000.00")) == (D("6000.00"), D("1500.00"), D("2400.00"))
    assert CongressMirror.sizes(D("12345.67")) == (D("740.74"), D("185.18"), D("296.29"))


def test_construction_makes_no_request_and_no_file(monkeypatch):
    class NoRequests(requests.Session):
        def request(self, *args, **kwargs):
            pytest.fail("no request while constructing")

    monkeypatch.setattr(requests, "Session", NoRequests)
    existed = store_module.DEFAULT_PATH.exists()
    s = CongressMirror()
    assert isinstance(s.source, HouseClerkSource) and isinstance(s.source._session, NoRequests)
    assert s.store.path == store_module.DEFAULT_PATH
    assert store_module.DEFAULT_PATH.exists() == existed


def test_first_trading_day_runs_pick_checks_mirror_checks(tmp_path):
    s = Setup(tmp_path, now=MIRROR + ONE_MINUTE)
    worker = Worker(s.runner, s.runner.registry, s.season, s.clock)
    due = [(at.astimezone(NEW_YORK).strftime("%H:%M"), name) for at, name in worker.due_slots(C, s.clock())]
    assert due == [("09:30", "pick"), ("09:30", "checks"), ("09:35", "mirror"), ("09:35", "checks")]
    calendar = MarketCalendar()
    feb = slots(s.strategy.schedules[0], calendar, datetime(2027, 2, 1, tzinfo=NEW_YORK),
                datetime(2027, 4, 1, tzinfo=NEW_YORK))
    assert [at.astimezone(NEW_YORK).strftime("%Y-%m-%d %H:%M") for at in feb] == ["2027-02-01 09:30",
                                                                                 "2027-03-01 09:30"]


# ---- new buy ----

def test_new_buy_is_six_percent_and_the_entry_is_the_fill_price(tmp_path):
    s = Setup(tmp_path, season=SEASON)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"))
    result = s.mirror()
    assert result.status == "ok"
    assert orders(result) == [("AAPL", "buy", None, 600000, "filled")]
    assert outcomes(result) == [("AAPL", "buy")]
    assert result.report["orders"] == [{"seq": 0, "symbol": "AAPL", "reason": "mirror_buy"}]
    assert s.state("pending") == [{"order_key": f"{C}:{result.run_id}:0", "symbol": "AAPL", "kind": "entry"}]
    [fill] = s.fills()
    assert fill["price"] == D("100.00") * D("1.0005")
    s.run("checks", MIRROR + timedelta(minutes=5))
    assert s.state("ladders")["AAPL"]["entry_price"] == fill["price"]
    assert s.state("pending") == []


def test_mirror_report_rows_hold_every_field(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL", owner="SP", low=50001, high=None, status="Amended"))
    result = s.mirror()
    report = result.report
    assert report["kind"] == "mirror" and report["outcome"] == "mirrored"
    assert report["decision_time"] == MIRROR.astimezone(UTC).isoformat()
    assert report["member"] == DOE and "pick" not in report
    assert report["import"] == {"new_filings": {"parsed": 1, "paper": 0, "parse_error": 0}, "new_transactions": 1,
                                "conflicts": 0, "fetched": 1, "errors": [], "blocked": False}
    assert (report["considered"], report["acted_on"]) == (1, 1)
    assert report["filings"] == [{"doc_id": "1001", "filing_date": "2026-12-20", "status": "parsed"}]
    assert report["rows"] == [{"doc_id": "1001", "row_number": 1, "owner": "SP", "ticker": "AAPL", "asset_type": "ST",
                               "transaction_type": "purchase", "traded": "2026-12-01", "amount_low": 50001,
                               "amount_high": None, "filing_status": "Amended", "outcome": "buy"}]


# ---- sells ----

def test_a_sale_and_a_partial_sale_sell_the_whole_holding(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.seed("AAPL", 10, "100.00")
    s.seed("MSFT", 7, "100.00")
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL", "sale"), tx(2, "MSFT", "partial_sale"),
              tx(3, "NVDA", "sale"))
    result = s.mirror()
    assert orders(result) == [("AAPL", "sell", 10, None, "filled"), ("MSFT", "sell", 7, None, "filled")]
    assert outcomes(result) == [("AAPL", "sell"), ("MSFT", "sell"), ("NVDA", "not_held")]
    assert result.report["orders"] == [{"seq": 0, "symbol": "AAPL", "reason": "mirror_sell"},
                                       {"seq": 1, "symbol": "MSFT", "reason": "mirror_sell"}]
    assert s.data.quote_calls == [("AAPL", "MSFT"), ("AAPL",), ("MSFT",)]  # one decision call, then the submits
    assert s.positions() == {}
    s.run("checks", MIRROR + timedelta(minutes=5))
    assert s.state("closing") == []


def test_a_sale_without_a_fresh_quote_is_closed_by_the_next_checks(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.seed("AAPL", 10, "100.00")
    s.data.ages = {"AAPL": timedelta(seconds=301)}
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL", "sale"))
    result = s.mirror()
    assert (result.status, result.orders, outcomes(result)) == ("ok", (), [("AAPL", "closing")])
    assert s.state("closing") == ["AAPL"]
    assert s.run("checks", MIRROR + timedelta(minutes=5)).orders == ()  # still stale
    s.data.ages = {}
    result = s.run("checks", MIRROR + timedelta(minutes=10))
    assert orders(result) == [("AAPL", "sell", 10, None, "filled")]
    assert result.report == {"kind": "checks", "orders": [{"seq": 0, "symbol": "AAPL", "reason": "disclosed_sale"}]}
    s.run("checks", MIRROR + timedelta(minutes=15))
    assert s.state("closing") == [] and s.positions() == {}


def test_a_closing_sell_replaces_a_ladder_order_of_the_same_symbol(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.seed("AAPL", 10, "100.00")
    s.set_state("closing", ["AAPL"])
    s.data.prices["AAPL"] = "80.00"  # a -20% add is due too
    result = s.run("checks", MIRROR + timedelta(minutes=5))
    assert orders(result) == [("AAPL", "sell", 10, None, "filled")]
    assert result.report["orders"] == [{"seq": 0, "symbol": "AAPL", "reason": "disclosed_sale"}]


def test_sells_come_before_buys(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.seed("MSFT", 10, "100.00")
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"), tx(2, "MSFT", "sale"))
    result = s.mirror()
    assert orders(result) == [("MSFT", "sell", 10, None, "filled"), ("AAPL", "buy", None, 600000, "filled")]
    assert s.state("pending") == [{"order_key": f"{C}:{result.run_id}:1", "symbol": "AAPL", "kind": "entry"}]
    assert [o["reason"] for o in result.report["orders"]] == ["mirror_sell", "mirror_buy"]


# ---- duplicates ----

def test_the_same_filing_acts_once(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"))
    assert len(s.mirror().orders) == 1
    result = s.mirror(day_after(MIRROR, 1))
    assert (result.orders, result.report["considered"], result.report["rows"]) == ((), 0, [])
    assert s.state("processed") == [[SOURCE, "1001"]]


def test_identical_rows_held_stock_and_amended_repeats(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.seed("MSFT", 10, "100.00")
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"), tx(2, "AAPL"), tx(3, "MSFT"))
    result = s.mirror()
    assert orders(result) == [("AAPL", "buy", None, 600000, "filled")]
    assert outcomes(result) == [("AAPL", "buy"), ("AAPL", "duplicate"), ("MSFT", "already_held")]
    assert s.positions()["MSFT"] == 10  # no add from a disclosure
    # An amendment that repeats the purchase is a duplicate, also after the position was sold.
    s.publish(filing("1002", date(2026, 12, 28)), tx(1, "AAPL", "sale", traded=date(2026, 12, 15)))
    assert outcomes(s.mirror(day_after(MIRROR, 1))) == [("AAPL", "sell")]
    assert "AAPL" not in s.positions()
    s.publish(filing("1003", date(2026, 12, 30)), tx(1, "AAPL", status="Amended"),
              tx(2, "AAPL", "sale", traded=date(2026, 12, 15), status="Amended"))
    result = s.mirror(day_after(MIRROR, 2))
    assert (result.orders, outcomes(result)) == ((), [("AAPL", "duplicate"), ("AAPL", "duplicate")])
    assert [SOURCE, "CA01", "Doe", "AAPL", "buy", "2026-12-01"] in s.state("trades")


# ---- ten-position limit ----

def test_ten_positions_block_a_new_buy(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    for i in range(10):
        s.seed(f"H{chr(65 + i)}", 1, "10.00")
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"))
    result = s.mirror()
    assert (result.orders, outcomes(result)) == ((), [("AAPL", "position_limit")])


def test_nine_positions_take_one_buy_and_a_sell_frees_no_slot(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    for i in range(9):
        s.seed(f"H{chr(65 + i)}", 1, "10.00")
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "HA", "sale"), tx(2, "AAPL"), tx(3, "MSFT"))
    result = s.mirror()
    assert orders(result) == [("HA", "sell", 1, None, "filled"), ("AAPL", "buy", None, 600000, "filled")]
    assert outcomes(result) == [("HA", "sell"), ("AAPL", "buy"), ("MSFT", "position_limit")]


# ---- politician change ----

def test_a_new_member_keeps_the_old_positions_under_the_stop_rules(tmp_path):
    s = Setup(tmp_path, [reply("P1", "more trades")])
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"), tx(2, "MSFT"), tx(3, "NVDA"))
    # Roe files the same day, while Doe is followed: processed without acting.
    s.publish(roe("2001", date(2026, 12, 28)), tx(1, "XOM"), tx(2, "JNJ"), tx(3, "PG"), tx(4, "KO"))
    s.data.prices["XOM"] = "100.00"
    assert len(s.mirror().orders) == 3
    feb = datetime(2027, 2, 1, 9, 30, tzinfo=NEW_YORK)
    result = s.run("pick", feb)
    assert result.status == "ok" and result.orders == ()
    assert (result.report["outcome"], result.report["previous"], result.report["member"]) == (
        "picked", DOE, {**ROE, "reason": "more trades"})
    assert [c["name"] for c in result.report["candidates"]] == ["Rick Roe", "Jane Doe"]
    assert s.state("pick_month") == "2027-02"
    assert s.positions() == {"AAPL": 60, "MSFT": 60, "NVDA": 60}
    result = s.run("checks", feb + timedelta(minutes=5))
    assert result.orders == ()
    s.data.prices.update(AAPL="90.00", MSFT="85.00", NVDA="80.00")
    result = s.run("checks", feb + timedelta(minutes=10))
    assert orders(result) == [("AAPL", "sell", 60, None, "filled"), ("MSFT", "buy", None, 150000, "filled"),
                              ("NVDA", "buy", None, 240000, "filled")]
    assert [o["reason"] for o in result.report["orders"]] == ["stop_loss", "add_15", "add_20"]
    # Roe's processed purchase is not bought now; Doe's later sale is not acted on.
    s.publish(filing("1002", date(2027, 2, 1)), tx(1, "MSFT", "sale", traded=date(2027, 1, 20)))
    result = s.mirror(datetime(2027, 2, 2, 9, 35, tzinfo=NEW_YORK))
    assert (result.orders, result.report["considered"], result.report["acted_on"]) == ((), 1, 0)
    assert result.report["member"] == {**ROE, "reason": "more trades"}
    # Roe's sale of the same symbol closes it.
    s.publish(roe("2002", date(2027, 2, 2)), tx(1, "MSFT", "sale", traded=date(2027, 1, 25)))
    result = s.mirror(datetime(2027, 2, 3, 9, 35, tzinfo=NEW_YORK))
    assert orders(result) == [("MSFT", "sell", 60 + 17, None, "filled")]
    assert "XOM" not in s.positions()


# ---- source outages and errors ----

@pytest.mark.parametrize("error, blocked", [(CongressDataError("HTTP 503"), False), (Blocked("HTTP 429"), True)])
def test_an_index_outage_still_acts_on_stored_filings(tmp_path, error, blocked):
    s = Setup(tmp_path)
    s.follow()
    s.store.add(filing("1001", date(2026, 12, 20)), FilingResult(PARSED, (tx(1, "AAPL"),)),
                (MIRROR - timedelta(days=1)).astimezone(UTC).isoformat())
    s.source.index_error = error
    result = s.mirror()
    assert result.status == "ok"
    assert orders(result) == [("AAPL", "buy", None, 600000, "filled")]
    assert result.report["import"]["blocked"] is blocked
    assert result.report["import"]["errors"][0].startswith("index 2027: ")


def test_a_failed_pdf_is_acted_on_once_stored(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"))
    s.source.results["1001"] = CongressDataError("HTTP 500")
    result = s.mirror()
    assert (result.status, result.orders, result.report["considered"]) == ("ok", (), 0)
    assert result.report["import"]["errors"] == ["1001: HTTP 500"]
    s.source.results["1001"] = FilingResult(PARSED, (tx(1, "AAPL"),))
    result = s.mirror(day_after(MIRROR, 1))
    assert orders(result) == [("AAPL", "buy", None, 600000, "filled")]


def test_market_data_and_store_errors_fail_the_run_and_the_next_run_retries(tmp_path, monkeypatch):
    s = Setup(tmp_path)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"))
    before = dump(s.db, LEDGER_TABLES)
    s.data.down = True
    result = s.mirror()
    assert (result.status, result.orders) == ("error", ()) and result.error.startswith("MarketDataError")
    assert dump(s.db, LEDGER_TABLES) == before
    s.data.down = False

    def broken():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(s.store, "filing_rows", broken)
    result = s.mirror(day_after(MIRROR, 1))
    assert result.status == "error" and result.error.startswith("OperationalError")
    assert dump(s.db, LEDGER_TABLES) == before
    monkeypatch.undo()
    result = s.mirror(day_after(MIRROR, 2))
    assert orders(result) == [("AAPL", "buy", None, 600000, "filled")]


def test_a_store_holding_other_tables_fails_the_run(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.strategy.store = CongressStore(s.db)  # the season database
    result = s.mirror()
    assert result.status == "error" and result.error.startswith("CongressDataError")


# ---- which filings ----

def test_first_run_acts_on_45_days_and_later_runs_on_new_filings(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.publish(filing("1001", date(2026, 11, 20)), tx(1, "AAPL"))  # 45 days before 2027-01-04
    s.publish(filing("1002", date(2026, 11, 19)), tx(1, "MSFT"))  # 46 days
    s.publish(filing("1003", date(2026, 11, 6)), tx(1, "NVDA"))  # 59 days
    late = (MIRROR + timedelta(hours=1)).astimezone(UTC).isoformat()
    s.store.add(filing("1004", date(2026, 12, 30)), FilingResult(PARSED, (tx(1, "NVDA"),)), late)
    result = s.mirror()
    assert orders(result) == [("AAPL", "buy", None, 600000, "filled")]
    assert (result.report["considered"], result.report["acted_on"]) == (3, 1)
    assert [r[0] for r in s.state("processed")] == [SOURCE] * 3
    assert sorted(r[1] for r in s.state("processed")) == ["1001", "1002", "1003"]
    # The next run sees the filing stored after the first, and one newly published.
    s.publish(filing("1005", date(2027, 1, 4)), tx(1, "MSFT", traded=date(2027, 1, 2)))
    result = s.mirror(day_after(MIRROR, 1))
    assert orders(result) == [("NVDA", "buy", None, 600000, "filled"), ("MSFT", "buy", None, 600000, "filled")]
    assert (result.report["considered"], result.report["acted_on"]) == (2, 2)


def test_paper_and_parse_error_filings_are_listed_without_rows(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), status=PAPER)
    s.publish(filing("1002", date(2026, 12, 21)), status=PARSE_ERROR)
    result = s.mirror()
    assert [(f["doc_id"], f["status"]) for f in result.report["filings"]] == [("1001", "paper"), ("1002", "parse_error")]
    assert result.report["rows"] == [] and result.orders == ()


def test_no_member_processes_nothing(tmp_path):
    s = Setup(tmp_path)
    s.set_state("pick_month", "2027-01")
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"))
    result = s.mirror()
    assert (result.status, result.orders) == ("ok", ())
    assert result.report["outcome"] == "no_member" and result.report["member"] is None
    assert s.state("processed") is None and s.source.fetched == []



class SlowSource(Source):
    """Each PDF takes eight minutes, on the test's clock."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock

    def transactions(self, filing):
        self.clock.now += timedelta(minutes=8)
        return super().transactions(filing)


def test_quote_age_is_measured_after_a_slow_import(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.seed("MSFT", 10, "100.00")
    s.strategy.source = SlowSource(s.clock)
    s.data.ages = {"AAPL": timedelta(minutes=10), "MSFT": timedelta(minutes=10)}  # 2 minutes old at the run's start
    s.strategy.source.index.append(filing("1001", date(2026, 12, 20)))
    s.strategy.source.results["1001"] = FilingResult(PARSED, (tx(1, "AAPL"), tx(2, "MSFT", "sale")))
    s.clock.now = MIRROR + ONE_MINUTE
    result = s.runner.run_slot(C, "mirror", MIRROR)
    assert (result.status, result.orders) == ("ok", ())
    assert outcomes(result) == [("AAPL", "stale_quote"), ("MSFT", "closing")]
    assert s.state("closing") == ["MSFT"]


class StrictMarket(Market):
    """Fails the whole call on a symbol Alpaca calls invalid, as Alpaca does (HTTP 400)."""

    def latest_quotes(self, symbols, asset_class):
        if any("-" in s or s[0].isdigit() for s in symbols):
            raise MarketDataError("HTTP 400: invalid symbol")
        return super().latest_quotes(symbols, asset_class)


def test_a_ticker_alpaca_cannot_quote_is_no_data_and_others_still_buy(tmp_path):
    s = Setup(tmp_path)
    s.data = StrictMarket(s.clock, {"AAPL": "100.00", "BRK.B": "500.00"})
    s.runner = make_runner(s.db, [s.strategy], s.clock, s.data, s.season, lambda: s.client)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "BRK-B"), tx(2, "9988"), tx(3, "AAPL"), tx(4, "BRK.B"))
    result = s.mirror()
    assert result.status == "ok"
    assert outcomes(result) == [("BRK-B", "no_data"), ("9988", "no_data"), ("AAPL", "buy"), ("BRK.B", "buy")]
    assert s.data.quote_calls[0] == ("AAPL", "BRK.B")
    assert [o[0] for o in orders(result)] == ["AAPL", "BRK.B"]


# ---- skips ----

def test_each_skip_is_reported_with_no_order(tmp_path):
    s = Setup(tmp_path, prices={"STALE": "10.00", "BIG": "6000.01", "AAPL": "100.00"})
    s.follow()
    s.data.ages = {"STALE": timedelta(seconds=301)}
    s.publish(filing("1001", date(2026, 12, 20)),
              tx(1, "AAPL", "exchange"), tx(2, "AAPL", asset="OP"), tx(3, None, asset="BA"), tx(4, None, asset="GS"),
              tx(5, "XYZ", asset="CS"), tx(6, None), tx(7, "NODATA"), tx(8, "STALE"), tx(9, "BIG"))
    result = s.mirror()
    assert result.orders == ()
    assert outcomes(result) == [("AAPL", "exchange"), ("AAPL", "option"), (None, "cash_fund"), (None, "not_stock"),
                                ("XYZ", "not_stock"), (None, "no_ticker"), ("NODATA", "no_data"),
                                ("STALE", "stale_quote"), ("BIG", "too_expensive")]
    assert s.data.quote_calls == [("NODATA", "STALE", "BIG")]


def test_too_little_cash_skips_the_buy(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.seed("MSFT", 945, "100.00")  # $5,500 cash left
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"))
    result = s.mirror()
    assert (result.orders, outcomes(result)) == ((), [("AAPL", "cash")])


def test_a_purchase_sold_later_in_the_batch_is_superseded(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL", traded=date(2026, 12, 2)),
              tx(2, "AAPL", "sale", traded=date(2026, 12, 9)))
    result = s.mirror()
    assert (result.orders, outcomes(result)) == ((), [("AAPL", "superseded"), ("AAPL", "not_held")])
    assert s.data.quote_calls == []


def test_the_newest_traded_date_decides_across_filings(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL", "sale", traded=date(2026, 12, 2)))
    s.publish(filing("1002", date(2026, 12, 22)), tx(1, "AAPL", traded=date(2026, 12, 9)))
    result = s.mirror()
    assert outcomes(result) == [("AAPL", "superseded"), ("AAPL", "buy")]


# ---- the pick ----

def stock_filing(s, doc_id, filed, last, district, rows, first="Ann", status=PARSED, seen=None):
    f = filing(doc_id, filed, last=last, first=first, district=district)
    result = FilingResult(status, tuple(tx(i, f"T{i}") for i in range(1, rows + 1)))
    s.store.add(f, result, (seen or PICK - timedelta(days=1)).astimezone(UTC).isoformat())


def test_candidates_are_ranked_with_ties(tmp_path):
    s = Setup(tmp_path)
    stock_filing(s, "1", date(2026, 12, 1), "One", "AL01", 3)
    stock_filing(s, "2", date(2026, 12, 1), "Two", "AL02", 2)
    stock_filing(s, "3", date(2026, 12, 2), "Two", "AL02", 1, first="Bea")  # same member, new spelling
    stock_filing(s, "4", date(2026, 11, 20), "Three", "AL03", 2)
    stock_filing(s, "5", date(2026, 11, 20), "Three", "AL03", 1)
    stock_filing(s, "6", date(2026, 12, 5), "Zed", "NY01", 1)
    stock_filing(s, "7", date(2026, 12, 5), "Alpha", "AZ02", 1)
    stock_filing(s, "8", date(2026, 12, 5), "Beta", "AZ02", 1)
    stock_filing(s, "9", date(2026, 12, 5), "Paper", "PA01", 0, status=PAPER)
    s.store.add(filing("10", date(2026, 12, 5), last="Bonds", district="GA01"),
                FilingResult(PARSED, (tx(1, None, asset="GS"), tx(2, None), tx(3, "MUTL", asset="MF"))),
                (PICK - timedelta(days=1)).astimezone(UTC).isoformat())
    stock_filing(s, "11", date(2026, 11, 4), "Old", "OH01", 9)  # 61 days before
    stock_filing(s, "12", date(2026, 12, 5), "Late", "LA01", 9, seen=PICK + timedelta(hours=1))
    for i in range(13, 18):  # Tail17 is the 11th: left out
        stock_filing(s, str(i), date(2026, 11, 10), f"Tail{i}", "WY01", 1)
    ranked = s.strategy.candidates(date(2027, 1, 4), PICK)
    assert [(c["id"], c["key"][2], c["activity"]) for c in ranked] == [
        ("P1", "Two", 3), ("P2", "Three", 3), ("P3", "One", 3), ("P4", "Alpha", 1), ("P5", "Beta", 1),
        ("P6", "Zed", 1), ("P7", "Tail13", 1), ("P8", "Tail14", 1), ("P9", "Tail15", 1), ("P10", "Tail16", 1)]
    two = ranked[0]
    assert (two["name"], two["parsed"], two["newest"]) == ("Bea Two", 2, date(2026, 12, 2))


def pick_setup(tmp_path, replies=()):
    s = Setup(tmp_path, replies, now=PICK + ONE_MINUTE)
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL", traded=date(2026, 12, 3)),
              tx(2, "MSFT", "partial_sale", traded=date(2026, 12, 4), low=1000001, high=None))
    s.publish(filing("1002", date(2026, 12, 1)), status=PAPER)
    s.publish(roe("2001", date(2026, 12, 22)), tx(1, "NVDA", "sale", traded=date(2026, 12, 10), owner="SP"))
    return s


def test_prompt_matches_the_stored_text(tmp_path):
    s = pick_setup(tmp_path, [reply("P1")])
    s.set_state("member", ROE)
    result = s.run("pick", PICK)
    assert result.status == "ok"
    [prompt] = s.prompts()
    assert prompt == EXPECTED_PROMPT.read_text()
    for word in ("congress", "picker", "claude", "anthropic"):
        assert word not in prompt.lower()
    candidates = s.strategy.candidates(date(2027, 1, 4), s.clock())
    again = s.strategy.prompt(PICK, ROE, candidates, D("6000.00"), D("1500.00"), D("2400.00"))
    assert again == prompt


def test_a_valid_pick_sets_the_member(tmp_path):
    s = pick_setup(tmp_path, [reply(" p1 ", "most trades")])
    result = s.run("pick", PICK)
    assert result.status == "ok" and result.orders == () and result.rejections == ()
    report = result.report
    assert report["kind"] == "pick" and report["outcome"] == "picked"
    assert report["decision_time"] == PICK.astimezone(UTC).isoformat()
    assert report["import"]["new_filings"] == {"parsed": 2, "paper": 1, "parse_error": 0}
    assert report["candidates"] == [
        {"id": "P1", "member": {"source": SOURCE, "state_district": "CA01", "last_name": "Doe"}, "name": "Jane Doe",
         "activity": 2},
        {"id": "P2", "member": {"source": SOURCE, "state_district": "TX07", "last_name": "Roe"}, "name": "Rick Roe",
         "activity": 1}]
    assert (report["previous"], report["member"]) == (None, {**DOE, "reason": "most trades"})
    assert s.state("member") == {**DOE, "reason": "most trades"} and s.state("pick_month") == "2027-01"
    # Picking the followed member again is "unchanged"; a reason that is not a str is not kept.
    s.session.replies = ['{"member": "P1", "reason": 5}']
    result = s.run("pick", datetime(2027, 2, 1, 9, 30, tzinfo=NEW_YORK))
    assert result.report["outcome"] == "unchanged" and s.state("member") == DOE


def test_two_refused_picks_keep_the_member(tmp_path):
    s = pick_setup(tmp_path, [reply("P9"), json.dumps({"name": "Doe"})])
    s.set_state("member", ROE)
    result = s.run("pick", PICK)
    assert result.status == "ok"
    assert refused(result) == [(0, "unknown_member", {"member": "P9", "reason": "active trader"}),
                               (1, "invalid_pick", {"name": "Doe"})]
    assert result.report["outcome"] == "refused" and result.report["member"] == ROE
    assert s.state("member") == ROE and s.state("pick_month") is None


def test_no_candidates_means_no_model_call(tmp_path):
    s = Setup(tmp_path, now=PICK + ONE_MINUTE)
    s.publish(filing("1001", date(2026, 12, 20)), status=PAPER)
    result = s.run("pick", PICK)
    assert (result.status, result.report["outcome"], result.report["candidates"]) == ("ok", "no_candidates", [])
    assert s.session.calls == [] and s.state("member") is None


def test_pick_run_without_llm_or_with_llm_errors_is_an_error(tmp_path):
    s = pick_setup(tmp_path, [LLMTimeoutError("slow"), LLMTimeoutError("slow")])
    result = s.run("pick", PICK)
    assert result.status == "error" and result.error.startswith("LLMTimeoutError")
    s.runner.llm = None
    result = s.run("pick", datetime(2027, 2, 1, 9, 30, tzinfo=NEW_YORK))
    assert result.status == "error" and "no LLM client" in result.error
    assert s.state("member") is None


def test_the_first_mirror_of_a_month_picks_first(tmp_path):
    s = pick_setup(tmp_path, [reply("P1")])
    s.data.prices.update(AAPL="100.00")
    result = s.mirror()
    assert result.status == "ok"
    assert result.report["pick"]["outcome"] == "picked" and result.report["member"] == {**DOE, "reason": "active trader"}
    assert orders(result) == [("AAPL", "buy", None, 600000, "filled")]
    assert s.state("pick_month") == "2027-01"
    assert "pick" not in s.mirror(day_after(MIRROR, 1)).report


@pytest.mark.parametrize("llm", ["raises", "none"])
def test_a_failed_catch_up_pick_still_mirrors_the_current_member(tmp_path, llm):
    s = pick_setup(tmp_path, [LLMTimeoutError("slow"), LLMTimeoutError("slow")])
    s.follow(month="2026-12")
    if llm == "none":
        s.runner.llm = None
    result = s.mirror()
    assert result.status == "ok"
    assert result.report["pick"]["outcome"] == "error"
    assert result.report["pick"]["error"] == ("LLMTimeoutError" if llm == "raises" else "NoLLMClient")
    assert len(result.report["pick"]["candidates"]) == 2
    assert orders(result) == [("AAPL", "buy", None, 600000, "filled")]
    assert s.state("pick_month") == "2026-12"  # tried again by the next mirror
    s.session.replies = [reply("P2")]
    s.runner.llm = lambda: s.client
    result = s.mirror(day_after(MIRROR, 1))
    assert result.report["pick"]["outcome"] == "picked" and s.state("member")["last_name"] == "Roe"


# ---- dry runs ----

def test_dry_run_mirror_saves_nothing(tmp_path):
    s = Setup(tmp_path)
    s.follow()
    s.publish(filing("1001", date(2026, 12, 20)), tx(1, "AAPL"))
    before = dump(s.db, LEDGER_TABLES)
    result = s.runner.run_now(C, "mirror")
    assert result.status == "ok"
    assert orders(result) == [("AAPL", "buy", None, 600000, "dry_run")]
    assert dump(s.db, LEDGER_TABLES) == before
    # The filing was imported but is still new to the next real run.
    assert orders(s.mirror()) == [("AAPL", "buy", None, 600000, "filled")]


def test_a_candidate_shows_its_15_newest_trades(tmp_path):
    s = Setup(tmp_path)
    f = filing("1001", date(2026, 12, 20))
    rows = tuple(tx(i, f"T{i}", traded=date(2026, 11, 1) + timedelta(days=i)) for i in range(1, 21))
    s.store.add(f, FilingResult(PARSED, (*rows, tx(21, "EX", "exchange"))), PICK.astimezone(UTC).isoformat())
    [c] = s.strategy.candidates(date(2027, 1, 4), PICK)
    assert c["activity"] == 21 and (c["purchases"], c["sales"]) == (20, 0)
    assert [t["ticker"] for t in c["trades"]] == [f"T{i}" for i in range(20, 5, -1)]
