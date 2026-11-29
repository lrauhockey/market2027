"""Option contracts and the ledger's short options: OCC symbols, fills, collateral, settlement and splits."""
import dataclasses
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from engine import options
from engine.interfaces import Quote as EngineQuote
from engine.ledger import Ledger, OrderRequest
from engine.options import (
    Contract,
    collateral_cents,
    contract_symbol,
    parse_contract,
    settle_due,
    usable_option_quote,
)
from engine.season import Competitor, init_season
from marketdata.base import Bar, MarketDataError, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar
from tests.runner_fakes import SEASON, A, FakeClock, dump

D = Decimal
W = "wheel"
NOW = datetime(2027, 1, 11, 10, 0, tzinfo=NEW_YORK)  # a Monday, market open
PUT = "XYZ270125P00045000"
CALL_50 = "XYZ270125C00050000"
EXPIRY = date(2027, 1, 25)
AFTER_CLOSE = datetime(2027, 1, 25, 16, 0, tzinfo=NEW_YORK)
LEDGER = ("cash", "positions", "orders", "fills", "cash_journal")
MONEY = ("cash", "positions", "cash_journal")


def oq(symbol, bid, ask, at=NOW):
    bid = D(bid) if isinstance(bid, str) else bid
    ask = D(ask) if isinstance(ask, str) else ask
    mid = (bid + ask) / 2 if isinstance(bid, Decimal) and isinstance(ask, Decimal) else D(1)
    return Quote(symbol, "option", mid, bid, ask, at, "fake")


def sq(symbol, price, at=NOW):
    return Quote(symbol, "stock", D(price), None, None, at, "fake")


class Book:
    """A season database and a ledger on a fake clock."""

    def __init__(self, tmp_path, season=SEASON, now=NOW):
        self.db = tmp_path / "season.db"
        init_season(self.db, season)
        self.season = season
        self.clock = FakeClock(now)
        self.led = Ledger(self.db, season, MarketCalendar(), self.clock)
        self.keys = 0

    def order(self, symbol, side, quote, competitor=W, asset_class="option", **amount):
        self.keys += 1
        return self.led.submit(OrderRequest(competitor, f"k{self.keys}", symbol, asset_class, side, **amount), quote)

    def sell(self, symbol, contracts, bid="0.80", ask="0.90", **kw):
        return self.order(symbol, "sell", oq(symbol, bid, ask, self.clock.now), quantity=contracts, **kw)

    def close(self, symbol, contracts, bid="0.30", ask="0.40", **kw):
        return self.order(symbol, "buy", oq(symbol, bid, ask, self.clock.now), quantity=contracts, **kw)

    def stock(self, symbol, side, shares, price="100.00", competitor=W):
        return self.order(symbol, side, sq(symbol, price, self.clock.now), competitor, "stock", quantity=shares)

    def money(self, competitor=W):
        return (self.led.cash(competitor), self.led.positions(competitor), self.led.journal(competitor))

    def position(self, symbol, competitor=W):
        return next((p for p in self.led.positions(competitor) if p["symbol"] == symbol), None)


@pytest.fixture
def book(tmp_path):
    b = Book(tmp_path)
    yield b
    b.led.close()


def assert_invariant(led, competitor=W):
    """cash >= reserved, every short call covered, and the journal sums to the cash."""
    assert led.cash(competitor) >= led.reserved_cash(competitor)
    held = {p["symbol"]: p["quantity"] for p in led.positions(competitor) if p["asset_class"] == "stock"}
    for p in led.positions(competitor):
        c = parse_contract(p["symbol"]) if p["asset_class"] == "option" else None
        if c is not None and c.kind == "call":
            calls = sum(-q["quantity"] for q in led.positions(competitor)
                        if q["asset_class"] == "option" and parse_contract(q["symbol"]).kind == "call"
                        and parse_contract(q["symbol"]).underlying == c.underlying)
            assert held.get(c.underlying, 0) >= calls * 100
    total = sum(row["amount_cents"] for row in led.journal(competitor))
    assert led.starting_cash(competitor) + D(total).scaleb(-2) == led.cash(competitor)


# ---- OCC symbols ----

def test_parse_contract_reads_root_date_kind_and_strike():
    assert parse_contract("XYZ270115P00045000") == Contract("XYZ", date(2027, 1, 15), "put", D("45.000"))
    assert parse_contract("AAPL261218C00182500") == Contract("AAPL", date(2026, 12, 18), "call", D("182.5"))
    assert parse_contract("F270115P00000500") == Contract("F", date(2027, 1, 15), "put", D("0.5"))
    assert parse_contract("XYZ1270115P00045000") == Contract("XYZ1", date(2027, 1, 15), "put", D(45))
    assert parse_contract("ABCDEF270115C00001000").underlying == "ABCDEF"


@pytest.mark.parametrize("symbol", [
    "xyz270115P00045000", "XYZ270115p00045000", "XYZ271315P00045000", "XYZ270230P00045000",
    "XYZ270115P00000000", "XYZ270115X00045000", "XYZ270115P0004500", "XYZ270115P000450000",
    "XYZ270115P00045000 ", " XYZ270115P00045000", "XYZ270115P00045000\n", "1XY270115P00045000",
    "ABCDEFG270115P00045000", "270115P00045000", "XYZ27011P00045000", "XY.Z270115P00045000",
    "XYZ２70115P00045000", "", "XYZ", None, 123, b"XYZ270115P00045000",
])
def test_parse_contract_refuses_malformed_symbols(symbol):
    assert parse_contract(symbol) is None


@pytest.mark.parametrize("symbol", [
    "XYZ270115P00045000", "AAPL261218C00182500", "F270115P00000500", "XYZ1270115P00045000",
    "BRKB261204C00290000", "KO261218P00060000", "SPY270115C99999999",
])
def test_contract_symbol_round_trips(symbol):
    c = parse_contract(symbol)
    assert contract_symbol(c.underlying, c.expiry, c.kind, c.strike) == symbol


@pytest.mark.parametrize("strike", [D(0), D(-1), D("45.0005"), D(100000), D("NaN"), D("Infinity")])
def test_contract_symbol_refuses_bad_strikes(strike):
    with pytest.raises(ValueError):
        contract_symbol("XYZ", date(2027, 1, 15), "put", strike)


def test_contract_symbol_refuses_bad_parts():
    for args in (("xyz", date(2027, 1, 15), "put", D(45)), ("XYZ", date(2027, 1, 15), "straddle", D(45)),
                 ("ABCDEFG", date(2027, 1, 15), "put", D(45))):
        with pytest.raises(ValueError):
            contract_symbol(*args)
    with pytest.raises(TypeError):
        contract_symbol("XYZ", date(2027, 1, 15), "put", 45.0)
    assert contract_symbol("XYZ", date(2027, 1, 15), "put", D("99999.999")) == "XYZ270115P99999999"


def test_collateral_is_exact_cents():
    assert collateral_cents(parse_contract(PUT), 4) == 1800000
    assert collateral_cents(parse_contract("XYZ270115P00022500"), 8) == 1800000
    assert collateral_cents(parse_contract("XYZ270115P00000001"), 3) == 30  # 0.001 x 100 x 3 dollars


# ---- the quote rule ----

GOOD = oq(PUT, "0.80", "0.90")
BAD_QUOTES = {
    "none": None,
    "zero bid": oq(PUT, "0", "0.90"),
    "negative bid": oq(PUT, "-0.10", "0.90"),
    "missing bid": oq(PUT, None, "0.90"),
    "missing ask": oq(PUT, "0.80", None),
    "zero ask": oq(PUT, "0.80", "0"),
    "crossed": oq(PUT, "0.95", "0.90"),
    "nan bid": dataclasses.replace(GOOD, bid=D("NaN")),
    "infinite ask": dataclasses.replace(GOOD, ask=D("Infinity")),
    "bool bid": oq(PUT, True, D("0.90")),
    "int bid": dataclasses.replace(GOOD, bid=1, ask=D(2)),
    "wrong symbol": dataclasses.replace(GOOD, symbol=CALL_50),
    "stock class": dataclasses.replace(GOOD, asset_class="stock"),
    "engine quote": EngineQuote(PUT, "option", D("0.85"), NOW),
}


def test_usable_option_quote():
    assert usable_option_quote(GOOD, PUT)
    assert not usable_option_quote(dataclasses.replace(GOOD, timestamp=datetime(2027, 1, 11, 15, 0)), PUT)
    assert usable_option_quote(oq(PUT, "0.90", "0.90"), PUT)  # bid equal to ask
    for name, quote in BAD_QUOTES.items():
        assert not usable_option_quote(quote, PUT), name


# ---- sell to open and buy to close ----

def test_sell_put_fills_at_the_bid_and_reserves_collateral(book):
    result = book.sell(PUT, 4)
    assert (result.status, result.fill_price, result.gross_cents, result.realized_pnl_cents) == (
        "filled", D("0.80"), 32000, None)
    assert book.led.cash(W) == D("100320.00")
    assert book.led.reserved_cash(W) == D("18000.00")
    assert book.led.positions(W) == [{"symbol": PUT, "asset_class": "option", "quantity": D(-4),
                                      "cost_basis": D("-320.00"), "average_cost": D(80)}]
    [fill] = book.led.fills(W)
    assert (fill["side"], fill["quantity"], fill["price"], fill["gross_cents"]) == ("sell", 4, D("0.80"), 32000)
    [entry] = book.led.journal(W)
    assert (entry["kind"], entry["amount_cents"], entry["realized_pnl_cents"]) == ("sell", 32000, None)
    assert_invariant(book.led)


def test_selling_more_of_a_short_adds_to_it(book):
    book.sell(PUT, 2)
    book.sell(PUT, 1, bid="0.81")
    p = book.position(PUT)
    assert (p["quantity"], p["cost_basis"]) == (D(-3), D("-241.00"))
    assert book.led.reserved_cash(W) == D("13500.00")


def test_gross_rounds_down_on_sells_and_up_on_buys(book):
    book.sell(PUT, 3, bid="0.8333", ask="0.90")
    assert book.led.fills(W)[-1]["gross_cents"] == 24999  # 249.99
    result = book.close(PUT, 3, bid="0.10", ask="0.11111")
    assert result.gross_cents == 3334  # 33.333 rounded up
    assert result.realized_pnl_cents == 24999 - 3334


def test_buy_to_close_at_the_ask_releases_collateral(book):
    book.sell(PUT, 4)
    result = book.close(PUT, 4, ask="0.40")
    assert (result.status, result.fill_price, result.gross_cents, result.realized_pnl_cents) == (
        "filled", D("0.40"), 16000, 16000)
    assert book.led.cash(W) == D("100160.00")
    assert book.led.reserved_cash(W) == 0
    assert book.led.positions(W) == []
    assert book.led.journal(W)[-1]["kind"] == "buy"
    assert_invariant(book.led)


def test_partial_buy_to_close_is_pro_rata(book):
    book.sell(PUT, 3, bid="0.81")  # 243.00
    result = book.close(PUT, 2, ask="0.40")  # removes 162.00 of cost, pays 80.00
    assert result.realized_pnl_cents == 16200 - 8000
    p = book.position(PUT)
    assert (p["quantity"], p["cost_basis"]) == (D(-1), D("-81.00"))
    assert book.led.reserved_cash(W) == D("4500.00")


def rejects(book, result, reason, before):
    assert (result.status, result.reject_reason) == ("rejected", reason)
    assert book.money() == before


def test_put_collateral_must_fit_cash_minus_reserved(book):
    before = book.money()
    rejects(book, book.sell("XYZ270125P00250000", 5), "insufficient_collateral", before)
    assert book.sell("XYZ270125P00250000", 4).status == "filled"  # exactly 100,000.00
    before = book.money()
    # Free cash is now the 320.00 premium: a 1-contract put at 4.00 needs 400.00.
    rejects(book, book.sell("XYZ270125P00004000", 1), "insufficient_collateral", before)
    assert book.sell("XYZ270125P00003200", 1).status == "filled"  # 320.00, exactly free
    assert_invariant(book.led)


def test_stock_buy_cannot_spend_reserved_cash(book):
    book.sell("XYZ270125P00200000", 4)  # reserves 80,000.00; cash 100,320.00
    before = book.money()
    rejects(book, book.stock("ABC", "buy", 210, "100.00"), "insufficient_cash", before)  # 21,010.50 with slippage
    assert book.stock("ABC", "buy", 200, "100.00").status == "filled"  # 20,010.00
    assert_invariant(book.led)


def test_covered_shares_cannot_be_sold(book):
    book.stock("XYZ", "buy", 150)
    assert book.sell(CALL_50, 1).status == "filled"
    before = book.money()
    rejects(book, book.stock("XYZ", "sell", 51), "insufficient_position", before)
    assert book.stock("XYZ", "sell", 50).status == "filled"
    assert_invariant(book.led)


def test_calls_need_uncovered_shares(book):
    book.stock("XYZ", "buy", 199)
    before = book.money()
    rejects(book, book.sell(CALL_50, 2), "insufficient_shares", before)
    assert book.sell(CALL_50, 1).status == "filled"
    before = book.money()
    rejects(book, book.sell("XYZ270125C00055000", 1), "insufficient_shares", before)  # 99 uncovered
    assert_invariant(book.led)


def test_naked_call_is_refused(book):
    before = book.money()
    rejects(book, book.sell(CALL_50, 1), "insufficient_shares", before)


def test_buy_to_close_needs_the_short_and_the_cash(book):
    before = book.money()
    rejects(book, book.close(PUT, 1), "insufficient_position", before)
    book.sell(PUT, 2)
    before = book.money()
    rejects(book, book.close(PUT, 3), "insufficient_position", before)
    a, b = "XYZ270125P00250000", "XYZ270201P00250000"
    assert book.close(PUT, 2).status == "filled"
    book.sell(a, 2, bid="1.00", ask="1.10")
    book.sell(b, 2, bid="1.00", ask="1.10")
    assert book.led.reserved_cash(W) == D("100000.00")
    before = book.money()
    # Buying a back for 60,000.00 would leave less cash than b's 50,000.00 collateral.
    rejects(book, book.close(a, 2, bid="299", ask="300"), "insufficient_cash", before)
    assert book.close(a, 2, bid="1", ask="2").status == "filled"
    assert_invariant(book.led)


def test_only_the_options_competitor_trades_options(book):
    before = book.money(A)
    rejects_a = book.sell(PUT, 1, competitor=A)
    assert (rejects_a.status, rejects_a.reject_reason) == ("rejected", "options_not_allowed")
    assert book.money(A) == before
    assert book.close(PUT, 1, competitor=A).reject_reason == "options_not_allowed"


def test_expired_contract_and_expiry_day(book):
    before = book.money()
    rejects(book, book.sell("XYZ270108P00045000", 1), "expired_contract", before)
    assert book.sell("XYZ270111P00045000", 1).status == "filled"  # expires today: trades until the close


def test_market_closed(book):
    book.clock.now = datetime(2027, 1, 9, 12, 0, tzinfo=NEW_YORK)  # Saturday
    assert book.sell(PUT, 1).reject_reason == "market_closed"
    book.clock.now = datetime(2027, 1, 11, 16, 0, tzinfo=NEW_YORK)
    assert book.sell(PUT, 1).reject_reason == "market_closed"


@pytest.mark.parametrize("name", list(BAD_QUOTES))
def test_bad_quotes_are_missing_quote(book, name):
    before = book.money()
    result = book.order(PUT, "sell", BAD_QUOTES[name], quantity=1)
    rejects(book, result, "missing_quote", before)
    book.sell(PUT, 1)
    before = book.money()
    rejects(book, book.order(PUT, "buy", BAD_QUOTES[name], quantity=1), "missing_quote", before)


def test_naive_quote_time_raises_and_changes_nothing(book):
    before = dump(book.db, LEDGER)
    with pytest.raises(ValueError, match="naive"):
        book.order(PUT, "sell", dataclasses.replace(GOOD, timestamp=datetime(2027, 1, 11, 15, 0)), quantity=1)
    assert dump(book.db, LEDGER) == before


@pytest.mark.parametrize("field", ["bid", "ask"])
def test_float_bid_or_ask_raises_and_changes_nothing(book, field):
    before = dump(book.db, LEDGER)
    with pytest.raises(TypeError):
        book.order(PUT, "sell", dataclasses.replace(GOOD, **{field: 0.8}), quantity=1)
    assert dump(book.db, LEDGER) == before


def test_stale_quote_uses_the_season_option_limit(tmp_path):
    for limit in (1200, 60):
        season = dataclasses.replace(SEASON, stale_quote_seconds={**SEASON.stale_quote_seconds, "option": limit})
        (tmp_path / str(limit)).mkdir()
        b = Book(tmp_path / str(limit), season)
        at = b.clock.now
        assert b.order(PUT, "sell", oq(PUT, "0.80", "0.90", at - timedelta(seconds=limit + 1)),
                       quantity=1).reject_reason == "stale_quote"
        assert b.order(PUT, "sell", oq(PUT, "0.80", "0.90", at - timedelta(seconds=limit)),
                       quantity=1).status == "filled"
        b.led.close()


def test_option_order_shape_errors_raise(book):
    before = dump(book.db, LEDGER)
    with pytest.raises(ValueError, match="OCC"):
        book.order("XYZ", "sell", GOOD, quantity=1)
    with pytest.raises(ValueError, match="notional"):
        book.order(PUT, "sell", GOOD, notional=100)
    assert dump(book.db, LEDGER) == before
    assert book.order(PUT, "sell", GOOD, quantity=D("1.5")).reject_reason == "invalid_quantity"
    assert book.order(PUT, "sell", GOOD, quantity=0).reject_reason == "non_positive_amount"


def test_option_symbol_held_as_another_class_raises(book):
    book.stock(PUT, "buy", 1)  # a stock row under the contract's symbol (case 002)
    before = dump(book.db, LEDGER)
    for side in ("sell", "buy"):
        with pytest.raises(ValueError, match="already held as stock"):
            book.order(PUT, side, GOOD, quantity=1)
    assert dump(book.db, LEDGER) == before


def test_other_competitors_are_unchanged_by_reserves(book):
    assert book.led.reserved_cash(A) == 0
    assert book.stock("ABC", "buy", 999, "100.00", competitor=A).status == "filled"
    assert book.stock("ABC", "sell", 999, "100.00", competitor=A).status == "filled"


# ---- settlement ----

def settle_at(book, close, symbol=PUT, at=AFTER_CLOSE):
    book.clock.now = at
    return book.led.settle_option(W, symbol, close)


def test_put_assigned_below_the_strike(book):
    book.sell(PUT, 4)
    assert settle_at(book, D("44.00")) == "assigned"
    assert book.led.cash(W) == D("82320.00")
    assert book.led.reserved_cash(W) == 0
    assert book.led.positions(W) == [{"symbol": "XYZ", "asset_class": "stock", "quantity": D(400),
                                      "cost_basis": D("18000.00"), "average_cost": D(45)}]
    option_fill, stock_fill = book.led.fills(W)[1:]
    assert (option_fill["side"], option_fill["quantity"], option_fill["price"], option_fill["gross_cents"],
            option_fill["realized_pnl_cents"]) == ("buy", 4, 0, 0, 32000)
    assert (stock_fill["symbol"], stock_fill["side"], stock_fill["quantity"], stock_fill["price"],
            stock_fill["gross_cents"], stock_fill["realized_pnl_cents"]) == ("XYZ", "buy", 400, 45, 1800000, None)
    keys = [o["order_key"] for o in book.led.orders(W)][1:]
    assert keys == [f"settle:wheel:{PUT}:option", f"settle:wheel:{PUT}:stock"]
    assert all(o["status"] == "filled" for o in book.led.orders(W))
    expire, assign = book.led.journal(W)[1:]
    note = "assigned: XYZ put 45 expired 2027-01-25, close 44.00"
    assert (expire["kind"], expire["amount_cents"], expire["realized_pnl_cents"], expire["note"]) == (
        "expire", 0, 32000, note)
    assert (assign["kind"], assign["amount_cents"], assign["note"]) == ("assign", -1800000, note)
    assert_invariant(book.led)


def test_put_at_the_strike_expires_worthless(book):
    book.sell(PUT, 4)
    assert settle_at(book, D("45.00")) == "expired"
    assert book.led.cash(W) == D("100320.00")
    assert book.led.reserved_cash(W) == 0
    assert book.led.positions(W) == []
    assert book.led.fills(W)[-1]["realized_pnl_cents"] == 32000
    assert book.led.journal(W)[-1]["note"] == "expired: XYZ put 45 expired 2027-01-25, close 45.00"


def test_call_called_away_above_the_strike(book):
    book.stock("XYZ", "buy", 400, "45.00")  # cost 18,009.00 with 5 bps
    book.sell(CALL_50, 4, bid="0.60")
    cash = book.led.cash(W)
    assert settle_at(book, D("51.00"), CALL_50) == "called_away"
    assert book.led.cash(W) == cash + D("20000.00")
    assert book.led.positions(W) == []
    option_fill, stock_fill = book.led.fills(W)[2:]
    assert option_fill["realized_pnl_cents"] == 24000
    assert (stock_fill["side"], stock_fill["quantity"], stock_fill["price"], stock_fill["realized_pnl_cents"]) == (
        "sell", 400, 50, 2000000 - 1800900)
    assert book.led.journal(W)[-1]["kind"] == "call_away"
    assert book.led.journal(W)[-1]["note"] == "called away: XYZ call 50 expired 2027-01-25, close 51.00"


def test_call_at_the_strike_expires_and_keeps_the_shares(book):
    book.stock("XYZ", "buy", 100, "45.00")
    book.sell(CALL_50, 1, bid="0.60")
    assert settle_at(book, D(50), CALL_50) == "expired"
    assert [(p["symbol"], p["quantity"]) for p in book.led.positions(W)] == [("XYZ", 100)]


def test_settle_twice_changes_nothing(book):
    book.sell(PUT, 4)
    settle_at(book, D("44.00"))
    before = dump(book.db, LEDGER)
    assert book.led.settle_option(W, PUT, D("44.00")) is None
    assert dump(book.db, LEDGER) == before


def test_settle_before_the_close_or_off_a_trading_day_raises(book):
    book.sell(PUT, 4)
    before = dump(book.db, LEDGER)
    with pytest.raises(ValueError, match="before"):
        settle_at(book, D(44), at=AFTER_CLOSE - timedelta(microseconds=1))
    with pytest.raises(ValueError, match="not a trading day"):
        settle_at(book, D(44), "XYZ270123P00045000")  # a Saturday
    with pytest.raises(ValueError):
        settle_at(book, D(44), "XYZ")
    assert dump(book.db, LEDGER) == before


@pytest.mark.parametrize("close, error", [
    (D(0), ValueError), (D(-1), ValueError), (0, ValueError), (D("NaN"), ValueError),
    (D("Infinity"), ValueError), (44.0, TypeError), (True, TypeError), ("44", TypeError), (None, TypeError),
])
def test_bad_close_raises_and_changes_nothing(book, close, error):
    book.sell(PUT, 4)
    before = dump(book.db, LEDGER)
    with pytest.raises(error):
        settle_at(book, close)
    assert dump(book.db, LEDGER) == before


def test_settle_holding_nothing_is_none(book):
    book.clock.now = AFTER_CLOSE
    assert book.led.settle_option(W, PUT, D(44)) is None
    assert book.led.orders(W) == []


class Bars:
    """daily_bars only; records each call, or raises MarketDataError when `failing`."""

    def __init__(self, bars=None):
        self.calendar = MarketCalendar()
        self.bars = dict(bars or {})
        self.calls = []
        self.failing = False

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        self.calls.append((tuple(symbols), asset_class, start, end, adjustment))
        if self.failing:
            raise MarketDataError("bars down")
        return {s: [b for b in self.bars[s] if start <= b.day <= end] for s in symbols if s in self.bars}


def close_bar(day, close):
    return Bar(day, close, close, close, close, D(1000))


def test_settle_due_reads_raw_closes_once_per_expiry_day(book, caplog):
    book.sell(PUT, 4)
    book.sell("ABC270125P00020000", 1)
    book.sell("XYZ270201P00040000", 1)  # not due yet
    market = Bars({"XYZ": [close_bar(EXPIRY, D(44))]})
    assert settle_due(book.led, market, W, AFTER_CLOSE - timedelta(seconds=1)) == {}
    assert market.calls == []
    book.clock.now = AFTER_CLOSE
    assert settle_due(book.led, market, W, AFTER_CLOSE) == {PUT: "assigned"}
    assert market.calls == [(("ABC", "XYZ"), "stock", EXPIRY, EXPIRY, "raw")]
    assert "ABC270125P00020000" in caplog.text  # no ABC bar: left open and logged
    assert book.position("ABC270125P00020000") is not None
    market.bars["ABC"] = [close_bar(date(2027, 1, 22), D(19)), close_bar(EXPIRY, D(0))]
    assert settle_due(book.led, market, W, AFTER_CLOSE) == {}  # a zero close is unusable
    market.bars["ABC"] = [close_bar(EXPIRY, D(21))]
    assert settle_due(book.led, market, W, AFTER_CLOSE) == {"ABC270125P00020000": "expired"}


def test_settle_due_leaves_everything_on_market_data_error(book):
    book.sell(PUT, 4)
    market = Bars({"XYZ": [close_bar(EXPIRY, D(44))]})
    market.failing = True
    book.clock.now = AFTER_CLOSE
    before = dump(book.db, LEDGER)
    assert settle_due(book.led, market, W, AFTER_CLOSE) == {}
    assert dump(book.db, LEDGER) == before


def test_is_due_in_the_repeated_hour_matches_utc():
    calendar = MarketCalendar()
    c = parse_contract("XYZ271105P00045000")  # the 2027 fall back is 2027-11-07
    close = datetime(2027, 11, 5, 16, 0, tzinfo=NEW_YORK)
    assert options.is_due(calendar, c, close) == options.is_due(calendar, c, close.astimezone(UTC))
    assert options.is_due(calendar, c, datetime(2027, 11, 7, 1, 30, fold=1, tzinfo=NEW_YORK))
    assert not options.is_due(calendar, parse_contract("XYZ281105P00045000"), close)  # outside the calendar


# ---- splits ----

def test_two_for_one_split_doubles_contracts_and_halves_the_strike(book):
    book.sell(PUT, 4)
    book.clock.now = NOW + timedelta(hours=1)
    book.led.apply_split("XYZ", 2, 1)
    assert book.led.positions(W) == [{"symbol": "XYZ270125P00022500", "asset_class": "option", "quantity": D(-8),
                                      "cost_basis": D("-320.00"), "average_cost": D(40)}]
    assert book.led.reserved_cash(W) == D("18000.00")
    [entry] = book.led.journal(W)[1:]
    assert (entry["kind"], entry["symbol"], entry["amount_cents"]) == ("split", "XYZ270125P00022500", 0)
    assert entry["note"] == f"split 2-for-1: {PUT} x4 -> XYZ270125P00022500 x8"
    assert_invariant(book.led)


def test_split_in_the_call_phase_keeps_the_calls_covered(book):
    book.stock("XYZ", "buy", 400, "45.00")
    book.sell(CALL_50, 4, bid="0.60")
    book.led.apply_split("XYZ", 2, 1)
    held = {p["symbol"]: p["quantity"] for p in book.led.positions(W)}
    assert held == {"XYZ": 800, "XYZ270125C00025000": -8}
    assert_invariant(book.led)
    assert book.stock("XYZ", "sell", 1).reject_reason == "insufficient_position"


@pytest.mark.parametrize("num, den", [(3, 2), (1, 2), (1, 10)])
def test_other_split_ratios_with_an_option_open_raise(book, num, den):
    book.sell(PUT, 4)
    book.stock("ABC", "buy", 10, competitor=A)
    before = dump(book.db, LEDGER)
    with pytest.raises(ValueError, match=f"wheel holds option {PUT}"):
        book.led.apply_split("XYZ", num, den, sq("XYZ", "100.00"))
    assert dump(book.db, LEDGER) == before


def test_split_to_an_unrepresentable_strike_raises(book):
    book.sell("XYZ270125P00045001", 1)
    before = dump(book.db, LEDGER)
    with pytest.raises(ValueError, match="multiple of 0.001"):
        book.led.apply_split("XYZ", 2, 1)
    assert dump(book.db, LEDGER) == before


def test_stock_only_split_is_unchanged(book):
    book.sell("ABC270125P00020000", 1)
    book.stock("XYZ", "buy", 10, competitor=A)
    book.led.apply_split("XYZ", 3, 2)
    assert book.position("XYZ", A)["quantity"] == 15
    assert book.position("ABC270125P00020000")["quantity"] == -1


@pytest.mark.parametrize("price, error", [
    (D(0), ValueError), (D(-5), ValueError), (D("NaN"), ValueError), (100.0, TypeError), (True, TypeError),
])
def test_split_quote_is_checked_and_changes_nothing(book, price, error):
    book.stock("XYZ", "buy", 10, competitor=A)
    before = dump(book.db, LEDGER)
    with pytest.raises(error):
        book.led.apply_split("XYZ", 1, 3, Quote("XYZ", "stock", price, None, None, NOW, "fake"))
    with pytest.raises(error):
        book.led.apply_split("XYZ", 2, 1, Quote("XYZ", "stock", price, None, None, NOW, "fake"))
    assert dump(book.db, LEDGER) == before


# ---- valuation and metrics ----

def two_options_season():
    second = Competitor("wheel-2", "Second wheel", "options", "test")
    return dataclasses.replace(SEASON, competitors=(*SEASON.competitors, second))


def value_row(db, competitor):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT positions_value_cents, value_cents FROM valuation_competitors"
                            " WHERE competitor_id = ? ORDER BY valuation_id DESC LIMIT 1", (competitor,)).fetchone()
    finally:
        conn.close()


def test_short_option_valued_at_the_midpoint(tmp_path):
    from engine.valuation import Valuer
    from tests.runner_fakes import Market
    b = Book(tmp_path)
    b.sell(PUT, 4)
    b.stock("XYZ", "buy", 10, "50.00", competitor=A)
    market = Market(bars={"SPY": [close_bar(date(2027, 1, 4), D(500))]})
    at = datetime(2027, 1, 11, 16, 0, tzinfo=NEW_YORK)
    b.clock.now = at + timedelta(minutes=1)
    market.quotes = {(PUT, "option"): oq(PUT, "0.80", "0.90", at), ("XYZ", "stock"): sq("XYZ", "50.00", at),
                     ("SPY", "stock"): sq("SPY", "500", at)}
    valuer = Valuer(b.db, SEASON, market, b.clock)
    result = valuer.snapshot_slot(at)
    assert value_row(b.db, W) == (-34000, 10032000 - 34000)
    assert value_row(b.db, A)[0] == 50000
    assert ((PUT,), "option") in market.quote_calls
    conn = sqlite3.connect(b.db)
    price = conn.execute("SELECT price, source FROM valuation_prices WHERE valuation_id = ? AND symbol = ?",
                         (result.valuation_id, PUT)).fetchone()
    conn.close()
    assert (D(price[0]), price[1]) == (D("0.85"), "quote")
    # A later unusable quote carries the last good midpoint over.
    later = datetime(2027, 1, 12, 16, 0, tzinfo=NEW_YORK)
    b.clock.now = later + timedelta(minutes=1)
    market.quotes = {(PUT, "option"): oq(PUT, "0", "0.90", later), ("SPY", "stock"): sq("SPY", "500", later)}
    valuer.snapshot_slot(later)
    assert value_row(b.db, W)[0] == -34000


def test_never_priced_options_are_valued_at_each_holders_own_premium(tmp_path):
    from engine.valuation import Valuer
    from tests.runner_fakes import Market
    season = two_options_season()
    b = Book(tmp_path, season)
    b.sell(PUT, 4)  # premium 320.00
    b.sell(PUT, 1, bid="1.00", ask="1.10", competitor="wheel-2")  # premium 100.00
    market = Market(bars={"SPY": [close_bar(date(2027, 1, 4), D(500))]})
    at = datetime(2027, 1, 11, 16, 0, tzinfo=NEW_YORK)
    b.clock.now = at + timedelta(minutes=1)
    market.quotes = {("SPY", "stock"): sq("SPY", "500", at)}
    result = Valuer(b.db, season, market, b.clock).snapshot_slot(at)
    assert value_row(b.db, W)[0] == -32000
    assert value_row(b.db, "wheel-2")[0] == -10000
    conn = sqlite3.connect(b.db)
    price = conn.execute("SELECT price, source FROM valuation_prices WHERE valuation_id = ? AND symbol = ?",
                         (result.valuation_id, PUT)).fetchone()
    conn.close()
    assert (D(price[0]), price[1]) == (D("0.84"), "average_cost")  # 420.00 / (5 x 100) per share


def test_option_and_stock_rows_never_share_a_price(tmp_path):
    from engine.valuation import Valuer
    from tests.runner_fakes import Market
    b = Book(tmp_path)
    b.sell(PUT, 1)
    b.stock("XYZ", "buy", 10, "50.00", competitor=A)
    market = Market(bars={"SPY": [close_bar(date(2027, 1, 4), D(500))]})
    at = datetime(2027, 1, 11, 16, 0, tzinfo=NEW_YORK)
    b.clock.now = at + timedelta(minutes=1)
    market.quotes = {("XYZ", "stock"): sq("XYZ", "50.00", at), ("SPY", "stock"): sq("SPY", "500", at),
                     (PUT, "stock"): sq(PUT, "99.00", at)}  # a stock quote under the contract symbol
    Valuer(b.db, SEASON, market, b.clock).snapshot_slot(at)
    assert value_row(b.db, W)[0] == -8000  # its own premium, never the 99.00
    assert value_row(b.db, A)[0] == 50000


def test_buys_to_close_and_settlement_legs_count_as_closed_trades(tmp_path):
    from engine.metrics import leaderboard
    b = Book(tmp_path)
    b.sell(PUT, 4)
    b.close(PUT, 4, ask="0.40")  # +160.00
    b.sell("XYZ270125P00046000", 1, bid="0.50")
    b.stock("ABC", "buy", 10, competitor=A)
    b.stock("ABC", "sell", 10, "90.00", competitor=A)  # a loss
    b.clock.now = AFTER_CLOSE
    b.led.settle_option(W, "XYZ270125P00046000", D(45))  # assigned: option leg +50.00, stock buy NULL
    rows = {r["competitor_id"]: r for r in leaderboard(b.db, SEASON)["competitors"]}
    assert (rows[W]["closed_trades"], rows[W]["wins"]) == (2, 2)
    assert (rows[A]["closed_trades"], rows[A]["wins"]) == (1, 0)
