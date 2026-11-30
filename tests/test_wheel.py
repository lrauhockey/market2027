"""The wheel strategy through the real Runner: a full cycle with hand-calculated cash, and every rule."""
import dataclasses
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from engine.ledger import Ledger, OrderRequest
from engine.options import settle_due
from engine.schedule import slots
from engine.strategy import StateStore, _decode
from llm.client import LLMClient
from marketdata.base import Bar, MarketDataError, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar
from marketdata.fake import FakeProvider
from strategies import wheel as wheel_module
from strategies.wheel import Wheel, contract_count, select_contract
from tests.llm_fakes import KEYS, FakeSession
from tests.llm_fakes import models as fake_models
from tests.runner_fakes import SEASON, FakeClock, dump, make_db, make_runner

D = Decimal
W = "wheel"
ZERO = timedelta(0)
ONE_MINUTE = timedelta(minutes=1)
OPEN1 = datetime(2027, 1, 11, 9, 40, tzinfo=NEW_YORK)  # a Monday
OPEN_NEXT = datetime(2027, 1, 19, 9, 40, tzinfo=NEW_YORK)  # Tuesday after the MLK holiday
CHECK1 = datetime(2027, 1, 11, 9, 45, tzinfo=NEW_YORK)
PUT = "XYZ270125P00045000"  # 14 days after OPEN1
SETTLE1 = datetime(2027, 1, 26, 9, 30, tzinfo=NEW_YORK)  # first checks after the put's expiry
CALL49, CALL50 = "XYZ270209C00049000", "XYZ270209C00050000"  # 14 days after SETTLE1
SETTLE2 = datetime(2027, 2, 10, 9, 30, tzinfo=NEW_YORK)
OPEN2 = datetime(2027, 2, 16, 9, 40, tzinfo=NEW_YORK)  # Tuesday after Presidents' Day
PUT2 = "XYZ270302P00045000"
RESELL = "XYZ270209P00045000"  # a put 14 days after SETTLE1
LEDGER_TABLES = ("cash", "positions", "orders", "fills", "cash_journal", "strategy_state")


def _d(value):
    return D(value) if isinstance(value, str) else value


class Market(FakeProvider):
    """Stock prices and option bid/ask, stamped with the clock's time minus `ages`; calls recorded.

    `advance` moves the clock forward during each chain fetch (a slow request).
    """

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.stocks = {}  # symbol -> price text
        self.options = {}  # contract -> (bid, ask), text, Decimal or None
        self.ages = {}
        self.fail = set()  # "stock", "option", "chain"
        self.advance = ZERO
        self.quote_calls, self.chain_calls, self.bar_calls = [], [], []

    def _refresh(self):
        now = self.clock()
        quotes = {s: Quote(s, "stock", D(p), None, None, now - self.ages.get(s, ZERO), "fake")
                  for s, p in self.stocks.items()}
        for s, (bid, ask) in self.options.items():
            bid, ask = _d(bid), _d(ask)
            mid = (bid + ask) / 2 if isinstance(bid, Decimal) and isinstance(ask, Decimal) else D(1)
            quotes[s] = Quote(s, "option", mid, bid, ask, now - self.ages.get(s, ZERO), "fake")
        self.set_quotes(quotes)

    def latest_quotes(self, symbols, asset_class):
        self.quote_calls.append((tuple(symbols), asset_class))
        if asset_class in self.fail:
            raise MarketDataError(f"{asset_class} quotes down")
        self._refresh()
        return super().latest_quotes(symbols, asset_class)

    def option_chain(self, *args):
        self.chain_calls.append(args)
        if "chain" in self.fail:
            raise MarketDataError("chain down")
        self._refresh()
        result = super().option_chain(*args)
        self.clock.now += self.advance
        return result

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        self.bar_calls.append((tuple(symbols), asset_class, start, end, adjustment))
        return super().daily_bars(symbols, asset_class, start, end, adjustment)


def reply(symbol, reason="liquid large cap"):
    return json.dumps({"symbol": symbol, "reason": reason})


class Setup:
    def __init__(self, tmp_path, replies=(), season=SEASON, llm=True):
        self.db = make_db(tmp_path, season)
        self.season = season
        self.clock = FakeClock(OPEN1)
        self.data = Market(self.clock)
        self.data.stocks = {"XYZ": "50.00", "ABC": "10.00", "BIG": "200.00", "QQQ": "100.00"}
        self.session = FakeSession(*replies, default=reply("XYZ"))
        self.client = LLMClient(fake_models(tmp_path), keys=KEYS, session=self.session)
        self.wheel = Wheel()
        self.wheel.symbols = ("ABC", "BIG", "QQQ", "XYZ")
        self.runner = make_runner(self.db, [self.wheel], self.clock, self.data, season,
                                  (lambda: self.client) if llm else None)

    def run(self, schedule, slot_at, late=ONE_MINUTE):
        self.clock.now = slot_at + late
        return self.runner.run_slot(W, schedule, slot_at)

    def ledger(self):
        return Ledger(self.db, self.season, MarketCalendar(), self.clock)

    def read(self, method, *args):
        led = self.ledger()
        try:
            return getattr(led, method)(W, *args)
        finally:
            led.close()

    def cash(self):
        return self.read("cash")

    def reserved(self):
        return self.read("reserved_cash")

    def held(self):
        return {p["symbol"]: (p["quantity"], p["cost_basis"]) for p in self.read("positions")}

    def fills(self):
        return self.read("fills")

    def submit(self, symbol, asset_class, side, quantity, quote):
        led = self.ledger()
        try:
            key = f"seed:{symbol}:{side}:{self.clock.now.isoformat()}"
            result = led.submit(OrderRequest(W, key, symbol, asset_class, side, quantity=quantity), quote)
        finally:
            led.close()
        assert result.status == "filled", result
        return result

    def seed_put(self, symbol, contracts, bid="1.00"):
        self.submit(symbol, "option", "sell", contracts,
                    Quote(symbol, "option", D(bid), D(bid), D(bid), self.clock.now, "fake"))

    def seed_stock(self, symbol, shares, price="45.00"):
        self.submit(symbol, "stock", "buy", shares, Quote(symbol, "stock", D(price), None, None, self.clock.now, "fake"))

    def state(self):
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute("SELECT value FROM strategy_state WHERE competitor_id = ? AND key = 'cycles'",
                               (W,)).fetchone()
        finally:
            conn.close()
        return None if row is None else _decode(json.loads(row[0]))

    def set_cycles(self, cycles):
        conn = sqlite3.connect(self.db)
        try:
            store = StateStore(conn, W, self.clock)
            store.set("cycles", cycles)
            store.write()
            conn.commit()
        finally:
            conn.close()

    def prompts(self):
        return [c["json"]["messages"][0]["content"] for c in self.session.calls]


def orders(result):
    return [(o["symbol"], o["asset_class"], o["side"], o["quantity"], o["status"]) for o in result.orders]


def utc_text(at):
    return at.astimezone(UTC).isoformat()


def close_bar(day, close):
    close = D(close)
    return Bar(day, close, close, close, close, D(1000))


def open_put(s):
    s.data.options = {PUT: ("0.80", "0.90")}
    result = s.run("open", OPEN1)
    assert orders(result) == [(PUT, "option", "sell", 4, "filled")]
    return result


# ---- identity and schedules ----

def test_identity_constants_and_schedules():
    w = Wheel()
    assert (w.id, w.slot) == ("wheel", "picker")
    assert w.symbols[:3] == ("MMM", "AOS", "ABT")
    m = wheel_module
    assert (m.SLOTS, m.SLOT, m.PRICE_MIN, m.PRICE_MAX, m.PUT_BELOW, m.CALL_ABOVE, m.TARGET_DAYS, m.EXPIRY_WINDOW,
            m.STRIKE_BAND, m.CLOSE_AT, m.OPEN_AT.isoformat(), m.CHECK_MINUTES) == (
        5, D("0.20"), 20, 150, D("0.10"), D("0.10"), 14, (7, 21), D("0.05"), D("0.50"), "09:40:00", 5)
    open_, checks = w.schedules
    calendar = MarketCalendar()
    jan = slots(open_, calendar, datetime(2027, 1, 1, tzinfo=NEW_YORK), datetime(2027, 2, 1, tzinfo=NEW_YORK))
    assert [s.astimezone(NEW_YORK).strftime("%a %d %H:%M") for s in jan] == [
        "Mon 04 09:40", "Mon 11 09:40", "Tue 19 09:40", "Mon 25 09:40"]
    day = slots(checks, calendar, datetime(2027, 1, 4, tzinfo=NEW_YORK), datetime(2027, 1, 5, tzinfo=NEW_YORK))
    assert len(day) == 78
    assert Wheel.slot_size(D("100000.00")) == D("20000.00")
    assert Wheel.slot_size(D("33333.33")) == D("6666.66")
    assert contract_count(D("20000.00"), D(45)) == 4 and contract_count(D("20000.00"), D(201)) == 0


# ---- acceptance 1: the full cycle ----

def test_full_cycle_put_assignment_call_called_away(tmp_path):
    s = Setup(tmp_path)
    # 1. XYZ at 50.00: target strike 45.00. Two other puts are further from 14 days or the target.
    s.data.options = {PUT: ("0.80", "0.90"), "XYZ270125P00044000": ("0.60", "0.70"),
                      "XYZ270122P00045000": ("0.70", "0.80")}
    result = s.run("open", OPEN1)
    assert result.status == "ok"
    assert orders(result) == [(PUT, "option", "sell", 4, "filled")]
    assert result.report == {"kind": "open", "outcome": "open_put", "symbol": "XYZ", "contract": PUT,
                             "contracts": 4, "orders": [{"seq": 0, "symbol": PUT, "reason": "open_put"}]}
    assert s.cash() == D("100320.00")  # + 4 x 0.80 x 100
    assert s.reserved() == D("18000.00")  # 4 x 45 x 100
    assert s.held() == {PUT: (D(-4), D("-320.00"))}
    assert s.state() == {"XYZ": {"started_at": utc_text(OPEN1), "phase": "put"}}
    assert "Symbols you can pick\nQQQ, XYZ\n" in s.prompts()[0]  # ABC at 10.00 and BIG at 200.00 are out
    assert s.data.chain_calls[0] == ("XYZ", "put", date(2027, 1, 18), date(2027, 2, 1), D("42.750"), D("47.250"))
    # The ask is far above 50% of the premium: nothing.
    assert s.run("checks", CHECK1).orders == ()

    # 2. The expiry close is 44.00: assigned at the next real run, before the strategy runs.
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 22), "46.00"), close_bar(date(2027, 1, 25), "44.00")])
    s.data.options = {}  # no call quoted yet: the call is sold at a later check
    result = s.run("checks", SETTLE1)
    assert (result.status, result.orders) == ("ok", ())
    assert s.data.bar_calls == [(("XYZ",), "stock", date(2027, 1, 25), date(2027, 1, 25), "raw")]
    assert s.cash() == D("82320.00")  # 100,320.00 - 400 x 45.00
    assert s.reserved() == 0
    assert s.held() == {"XYZ": (D(400), D("18000.00"))}
    option_leg, stock_leg = s.fills()[1:]
    assert (option_leg["symbol"], option_leg["side"], option_leg["realized_pnl_cents"]) == (PUT, "buy", 32000)
    assert (stock_leg["symbol"], stock_leg["side"], stock_leg["price"], stock_leg["quantity"]) == (
        "XYZ", "buy", D(45), D(400))
    assert s.state()["XYZ"]["phase"] == "call"

    # 3. Calls at 49 and 50 are equally near the 49.50 target: the higher strike is chosen.
    s.data.options = {CALL49: ("0.70", "0.80"), CALL50: ("0.60", "0.70")}
    result = s.run("checks", SETTLE1 + timedelta(minutes=5))
    assert orders(result) == [(CALL50, "option", "sell", 4, "filled")]
    assert result.report == {"kind": "checks", "orders": [{"seq": 0, "symbol": CALL50, "reason": "sell_call"}]}
    assert s.data.chain_calls[-1][:2] == ("XYZ", "call")
    assert s.cash() == D("82560.00")  # + 4 x 0.60 x 100

    # 4. The expiry close is 51.00: called away at 50.
    s.data.set_bars("XYZ", [close_bar(date(2027, 2, 9), "51.00")])
    s.data.options = {}
    result = s.run("checks", SETTLE2)
    assert (result.status, result.orders) == ("ok", ())
    assert s.cash() == D("102560.00")  # + 400 x 50.00
    assert s.held() == {}
    assert s.reserved() == 0
    call_leg, sold = s.fills()[-2:]
    assert (call_leg["symbol"], call_leg["realized_pnl_cents"]) == (CALL50, 24000)
    assert (sold["side"], sold["price"], sold["realized_pnl_cents"]) == ("sell", D(50), 200000)

    # 5. The cycle has left the state: the next open run opens a new one.
    assert s.state() == {}
    s.data.options = {PUT2: ("0.80", "0.90")}
    result = s.run("open", OPEN2)
    assert orders(result) == [(PUT2, "option", "sell", 4, "filled")]
    assert s.state() == {"XYZ": {"started_at": utc_text(OPEN2), "phase": "put"}}


# ---- acceptance 2 and 3: early close and worthless expiry ----

def test_early_close_at_half_the_premium_then_a_new_put(tmp_path):
    s = Setup(tmp_path)
    open_put(s)
    s.data.options = {PUT: ("0.30", "0.41")}
    assert s.run("checks", CHECK1).orders == ()  # 4 x 41 = 164.00 > 160.00
    s.data.options = {PUT: ("0.30", "0.40")}
    result = s.run("checks", CHECK1 + timedelta(minutes=5))  # 4 x 40 = 160.00 = 50% of 320.00
    assert orders(result) == [(PUT, "option", "buy", 4, "filled")]
    assert result.report == {"kind": "checks", "orders": [{"seq": 0, "symbol": PUT, "reason": "close_50"}]}
    assert s.cash() == D("100160.00")
    assert s.fills()[-1]["realized_pnl_cents"] == 16000
    assert s.reserved() == 0
    assert s.state()["XYZ"]["phase"] == "put"
    s.data.options = {PUT: ("0.80", "0.90")}
    result = s.run("checks", CHECK1 + timedelta(minutes=10))
    assert orders(result) == [(PUT, "option", "sell", 4, "filled")]
    assert result.report["orders"][0]["reason"] == "sell_put"


def test_worthless_expiry_keeps_the_premium_then_a_new_put(tmp_path):
    s = Setup(tmp_path)
    open_put(s)
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 25), "45.00")])
    s.data.options = {}
    assert s.run("checks", SETTLE1).orders == ()
    assert s.cash() == D("100320.00")
    assert s.fills()[-1]["realized_pnl_cents"] == 32000
    assert s.reserved() == 0 and s.held() == {}
    assert s.state()["XYZ"]["phase"] == "put"
    s.data.options = {RESELL: ("0.80", "0.90")}
    assert orders(s.run("checks", SETTLE1 + timedelta(minutes=5))) == [(RESELL, "option", "sell", 4, "filled")]


def test_call_expiring_at_its_strike_keeps_the_shares_and_sells_another(tmp_path):
    s = Setup(tmp_path)
    s.clock.now = SETTLE1
    s.seed_stock("XYZ", 400, "45.00")
    s.set_cycles({"XYZ": {"started_at": utc_text(OPEN1), "phase": "call"}})
    cost = s.read("positions")[0]["average_cost"]  # 45.0225 with slippage
    s.data.options = {"XYZ270209C00049500": ("0.60", "0.70")}
    assert orders(s.run("checks", SETTLE1 + timedelta(minutes=5))) == [
        ("XYZ270209C00049500", "option", "sell", 4, "filled")]
    assert s.data.chain_calls[-1][4:] == ((cost * D("1.10") * D("0.95")).quantize(D("0.001"), "ROUND_CEILING"),
                                          (cost * D("1.10") * D("1.05")).quantize(D("0.001"), "ROUND_FLOOR"))
    s.data.set_bars("XYZ", [close_bar(date(2027, 2, 9), "49.50")])
    s.data.options = {}
    s.run("checks", SETTLE2)
    assert s.held() == {"XYZ": (D(400), s.held()["XYZ"][1])}
    assert s.state()["XYZ"]["phase"] == "call"


# ---- acceptance 4: collateral ----

def test_open_reports_insufficient_cash_when_the_collateral_does_not_fit(tmp_path):
    s = Setup(tmp_path)
    s.clock.now = OPEN1
    s.seed_put("AAA270125P00225000", 4)  # reserves 90,000.00; free cash 10,400.00
    s.data.options = {PUT: ("0.80", "0.90")}
    before = dump(s.db, LEDGER_TABLES[:-1])
    result = s.run("open", OPEN1)
    assert result.orders == ()
    assert result.report == {"kind": "open", "outcome": "insufficient_cash", "symbol": "XYZ", "contract": PUT,
                             "contracts": 4, "orders": []}
    assert s.state() == {}
    assert dump(s.db, LEDGER_TABLES[:-1]) == before


def test_resell_waits_while_the_collateral_does_not_fit(tmp_path):
    s = Setup(tmp_path)
    s.clock.now = CHECK1
    s.set_cycles({"XYZ": {"started_at": utc_text(OPEN1), "phase": "put"},
                  "QQQ": {"started_at": utc_text(OPEN1), "phase": "put"}})
    s.seed_put("AAA270125P00225000", 4)  # free cash 10,400.00
    s.data.options = {PUT: ("0.80", "0.90"), "QQQ270125P00090000": ("1.00", "1.10")}
    assert s.run("checks", CHECK1).orders == ()  # XYZ needs 18,000.00, QQQ (2 x 90) 18,000.00
    s.data.stocks["QQQ"] = "50.00"  # QQQ's put now needs 18,000.00 too; still no fit
    assert s.run("checks", CHECK1 + timedelta(minutes=5)).orders == ()


def test_free_cash_is_shared_by_the_puts_of_one_run(tmp_path):
    s = Setup(tmp_path)
    s.clock.now = CHECK1
    s.set_cycles({"XYZ": {"started_at": utc_text(OPEN1), "phase": "put"},
                  "QQQ": {"started_at": utc_text(OPEN1), "phase": "put"}})
    s.seed_put("AAA270125P00200000", 4)  # reserves 80,000.00; free cash 20,400.00
    s.data.stocks["QQQ"] = "50.00"
    s.data.options = {PUT: ("0.80", "0.90"), "QQQ270125P00045000": ("0.80", "0.90")}
    result = s.run("checks", CHECK1)
    assert orders(result) == [("QQQ270125P00045000", "option", "sell", 4, "filled")]  # QQQ first; XYZ waits


# ---- acceptance 5: a split during a cycle ----

def test_split_during_the_put_phase_is_followed_by_the_strategy(tmp_path):
    s = Setup(tmp_path)
    open_put(s)
    led = s.ledger()
    try:
        led.apply_split("XYZ", 2, 1)
    finally:
        led.close()
    split = "XYZ270125P00022500"
    assert s.held() == {split: (D(-8), D("-320.00"))}
    assert s.reserved() == D("18000.00")
    s.data.options = {split: ("0.15", "0.20")}  # 8 x 20 = 160.00: 50% of 320.00
    result = s.run("checks", CHECK1)
    assert orders(result) == [(split, "option", "buy", 8, "filled")]
    assert s.state() == {"XYZ": {"started_at": utc_text(OPEN1), "phase": "put"}}


EXPIRY_EVENING = datetime(2027, 1, 25, 19, 0, tzinfo=NEW_YORK)  # the put's expiry day, after the close


def test_split_refused_again_once_the_settling_run_sells_a_new_option(tmp_path):
    # Why docs/OPTIONS.md settles by hand: the settling run sells a call on the same stock at once.
    s = Setup(tmp_path)
    open_put(s)
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 25), "44.00")])
    s.data.options = {CALL50: ("0.60", "0.70")}
    assert orders(s.run("checks", SETTLE1)) == [(CALL50, "option", "sell", 4, "filled")]
    led = s.ledger()
    try:
        with pytest.raises(ValueError, match=CALL50):
            led.apply_split("XYZ", 1, 2, Quote("XYZ", "stock", D("88.00"), None, None, s.clock.now, "fake"))
    finally:
        led.close()


def test_settling_by_hand_then_splitting_before_the_next_run(tmp_path):
    # The docs/OPTIONS.md procedure: settle_due with the worker stopped, apply_split, then the next run.
    s = Setup(tmp_path)
    open_put(s)
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 25), "44.00")])
    s.clock.now = EXPIRY_EVENING
    led = s.ledger()
    try:
        assert settle_due(led, s.data, W, s.clock()) == {PUT: "assigned"}
        led.apply_split("XYZ", 1, 2, Quote("XYZ", "stock", D("88.00"), None, None, s.clock.now, "fake"))
    finally:
        led.close()
    assert s.held() == {"XYZ": (D(200), D("18000.00"))}  # 400 shares at 45.00 become 200 at 90.00
    call = "XYZ270209C00099000"  # target 90.00 x 1.10
    s.data.options = {call: ("1.20", "1.30")}
    result = s.run("checks", SETTLE1)
    assert orders(result) == [(call, "option", "sell", 2, "filled")]
    assert s.data.bar_calls == [(("XYZ",), "stock", date(2027, 1, 25), date(2027, 1, 25), "raw")]  # by hand only


def test_whole_split_before_settlement_misjudges_the_assignment(tmp_path):
    # docs/OPTIONS.md: a split taking effect after the expiry must wait for settlement, whole ones too.
    s = Setup(tmp_path)
    open_put(s)
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 25), "44.00")])  # raw close: the 45 put is assigned
    s.clock.now = EXPIRY_EVENING
    led = s.ledger()
    try:
        led.apply_split("XYZ", 2, 1)
        assert settle_due(led, s.data, W, s.clock()) == {"XYZ270125P00022500": "expired"}
    finally:
        led.close()


def test_split_refused_before_the_expiry_misjudges_the_runners_settlement(tmp_path):
    # docs/OPTIONS.md: after a refused 3-for-2, the raw close 32.00 is 48.00 pre-split, yet the 45 put is assigned.
    s = Setup(tmp_path)
    open_put(s)
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 25), "32.00")])
    led = s.ledger()
    try:
        with pytest.raises(ValueError, match=PUT):
            led.apply_split("XYZ", 3, 2, Quote("XYZ", "stock", D("33.00"), None, None, s.clock.now, "fake"))
        s.clock.now = EXPIRY_EVENING
        assert settle_due(led, s.data, W, s.clock()) == {PUT: "assigned"}
    finally:
        led.close()


def test_split_before_the_expiry_settled_by_hand_on_pre_split_terms(tmp_path):
    # The docs/OPTIONS.md step 3b: settle_option with close x numerator / denominator, then the split.
    s = Setup(tmp_path)
    open_put(s)
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 25), "32.00")])
    s.clock.now = EXPIRY_EVENING
    led = s.ledger()
    try:
        close = s.data.daily_bars(["XYZ"], "stock", date(2027, 1, 25), date(2027, 1, 25), adjustment="raw")["XYZ"][0].close
        assert led.settle_option(W, PUT, close * 3 / 2) == "expired"
        led.apply_split("XYZ", 3, 2, Quote("XYZ", "stock", D("32.00"), None, None, s.clock.now, "fake"))
    finally:
        led.close()
    assert s.held() == {}
    assert (s.cash(), s.reserved()) == (D("100320.00"), 0)  # the premium is kept
    s.data.options = {"XYZ270209P00029000": ("0.40", "0.50")}  # target 32.00 x 0.90 = 28.80
    s.data.stocks["XYZ"] = "32.00"
    result = s.run("checks", SETTLE1)
    assert orders(result) == [("XYZ270209P00029000", "option", "sell", 6, "filled")]  # floor(20,000 / 2,900)


def test_whole_split_to_a_strike_that_does_not_divide_settled_by_hand_on_pre_split_terms(tmp_path):
    # docs/OPTIONS.md: a refused whole forward split takes step 3b with NUMERATOR = k, DENOMINATOR = 1.
    s = Setup(tmp_path)
    open_put(s)
    s.clock.now = EXPIRY_EVENING
    led = s.ledger()
    try:
        with pytest.raises(ValueError, match="not a multiple of 0.001"):  # 45 / 7 = 6.428571...
            led.apply_split("XYZ", 7, 1)
    finally:
        led.close()
    assert s.held() == {PUT: (D(-4), D("-320.00"))}
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 25), "7.00")])
    led = s.ledger()
    try:
        close = s.data.daily_bars(["XYZ"], "stock", date(2027, 1, 25), date(2027, 1, 25), adjustment="raw")["XYZ"][0].close
        assert led.settle_option(W, PUT, close * 7 / 1) == "expired"  # 49.00 pre-split, above the 45 strike
        led.apply_split("XYZ", 7, 1, Quote("XYZ", "stock", D("7.00"), None, None, s.clock.now, "fake"))
    finally:
        led.close()
    assert s.held() == {}
    assert (s.cash(), s.reserved()) == (D("100320.00"), 0)


def test_leftover_shares_are_sold_and_the_cycle_ends(tmp_path):
    s = Setup(tmp_path)
    s.clock.now = CHECK1
    s.seed_stock("XYZ", 50)
    s.set_cycles({"XYZ": {"started_at": utc_text(OPEN1), "phase": "call"}})
    result = s.run("checks", CHECK1)
    assert orders(result) == [("XYZ", "stock", "sell", 50, "filled")]
    assert result.report["orders"] == [{"seq": 0, "symbol": "XYZ", "reason": "sell_leftover"}]
    s.run("checks", CHECK1 + timedelta(minutes=5))
    assert s.state() == {}


# ---- acceptance 6: missing quotes ----

def test_no_stock_quote_for_the_pick_then_a_trade_next_week(tmp_path):
    s = Setup(tmp_path)
    del s.data.stocks["XYZ"]
    s.data.stocks["QQQ"] = "10.00"
    result = s.run("open", OPEN1)
    assert (result.orders, result.report["outcome"]) == ((), "no_candidates")
    assert s.session.calls == []
    s.data.stocks["XYZ"] = "50.00"
    s.data.options = {"XYZ270202P00045000": ("0.80", "0.90")}
    assert orders(s.run("open", OPEN_NEXT)) == [("XYZ270202P00045000", "option", "sell", 4, "filled")]


def test_stale_stock_quote_is_not_eligible(tmp_path):
    s = Setup(tmp_path)
    s.data.stocks = {"XYZ": "50.00"}
    s.data.ages["XYZ"] = timedelta(seconds=301)
    assert s.run("open", OPEN1).report["outcome"] == "no_candidates"


def test_empty_chain_opens_no_cycle_then_trades_next_week(tmp_path):
    s = Setup(tmp_path)
    result = s.run("open", OPEN1)
    assert (result.orders, result.report["outcome"], result.report["symbol"]) == ((), "no_contract", "XYZ")
    assert s.state() == {}
    s.data.options = {"XYZ270202P00045000": ("0.80", "0.90")}
    assert orders(s.run("open", OPEN_NEXT)) == [("XYZ270202P00045000", "option", "sell", 4, "filled")]


@pytest.mark.parametrize("quote", [("0", "0.90"), (None, "0.90"), ("0.95", "0.90"), ("0.80", None)])
def test_unusable_chain_quotes_order_nothing_then_trade(tmp_path, quote):
    s = Setup(tmp_path)
    s.clock.now = CHECK1
    s.set_cycles({"XYZ": {"started_at": utc_text(OPEN1), "phase": "put"}})
    s.data.options = {PUT: quote}
    assert s.run("checks", CHECK1).orders == ()
    s.data.options = {PUT: ("0.80", "0.90")}
    assert orders(s.run("checks", CHECK1 + timedelta(minutes=5))) == [(PUT, "option", "sell", 4, "filled")]


def test_stale_chain_quote_orders_nothing_then_trades(tmp_path):
    s = Setup(tmp_path)
    s.clock.now = CHECK1
    s.set_cycles({"XYZ": {"started_at": utc_text(OPEN1), "phase": "put"}})
    s.data.options = {PUT: ("0.80", "0.90")}
    s.data.ages[PUT] = timedelta(seconds=1201)
    assert s.run("checks", CHECK1).orders == ()
    s.data.ages[PUT] = timedelta(seconds=1200)
    assert orders(s.run("checks", CHECK1 + timedelta(minutes=5))) == [(PUT, "option", "sell", 4, "filled")]


def test_chain_quote_aging_during_the_fetch_is_refused(tmp_path):
    # Fresh when the run starts, too old once the slow chain request returns (case 029).
    s = Setup(tmp_path)
    s.clock.now = CHECK1
    s.set_cycles({"XYZ": {"started_at": utc_text(OPEN1), "phase": "put"}})
    s.data.options = {PUT: ("0.80", "0.90")}
    s.data.ages[PUT] = timedelta(seconds=1100)
    s.data.advance = timedelta(seconds=200)
    assert s.run("checks", CHECK1).orders == ()


def test_open_option_without_a_usable_or_fresh_quote_waits(tmp_path):
    s = Setup(tmp_path)
    open_put(s)
    for quote, age in ((("0", "0.40"), ZERO), (("0.30", "0.40"), timedelta(seconds=1201))):
        s.data.options = {PUT: quote}
        s.data.ages[PUT] = age
        assert s.run("checks", CHECK1 + timedelta(minutes=5 * len(s.data.quote_calls))).orders == ()
    s.data.options = {}
    assert s.run("checks", datetime(2027, 1, 11, 11, 0, tzinfo=NEW_YORK)).orders == ()
    s.data.options = {PUT: ("0.30", "0.40")}
    s.data.ages[PUT] = ZERO
    assert orders(s.run("checks", datetime(2027, 1, 11, 11, 5, tzinfo=NEW_YORK))) == [
        (PUT, "option", "buy", 4, "filled")]


def test_market_data_errors_leave_cycles_unchanged(tmp_path):
    s = Setup(tmp_path)
    open_put(s)
    s.data.fail = {"option"}
    result = s.run("checks", CHECK1)
    assert (result.status, result.orders) == ("ok", ())
    s.data.fail = set()
    s.set_cycles({**s.state(), "QQQ": {"started_at": utc_text(OPEN1), "phase": "put"}})
    s.data.fail = {"chain"}
    result = s.run("checks", CHECK1 + timedelta(minutes=5))
    assert (result.status, result.orders) == ("ok", ())
    s.data.fail = set()
    s.data.options = {PUT: ("0.80", "0.90"), "QQQ270125P00090000": ("1.00", "1.10")}
    assert orders(s.run("checks", CHECK1 + timedelta(minutes=10))) == [
        ("QQQ270125P00090000", "option", "sell", 2, "filled")]


def during_model_call(s, change):
    """Run `change(s)` while the picker call is in flight (a slow model, case 029)."""
    complete_json = s.client.complete_json

    def slow(*args, **kwargs):
        result = complete_json(*args, **kwargs)
        change(s)
        return result
    s.client.complete_json = slow


def test_put_is_selected_from_the_price_fetched_after_the_model_call(tmp_path):
    s = Setup(tmp_path)
    s.data.options = {PUT: ("0.80", "0.90"), "XYZ270125P00036000": ("0.30", "0.40")}

    def drop(s):
        s.clock.now += timedelta(seconds=600)
        s.data.stocks["XYZ"] = "40.00"
    during_model_call(s, drop)
    result = s.run("open", OPEN1)
    assert orders(result) == [("XYZ270125P00036000", "option", "sell", 5, "filled")]
    assert [c for c in s.data.quote_calls if c[1] == "stock"][-1] == (("XYZ",), "stock")


@pytest.mark.parametrize("change", [
    lambda s: s.data.ages.update(XYZ=timedelta(seconds=301)),
    lambda s: s.data.stocks.pop("XYZ"),
    lambda s: s.data.stocks.update(XYZ="19.99"),
    lambda s: s.data.stocks.update(XYZ="150.01"),
    lambda s: s.data.fail.add("stock"),
], ids=["stale", "missing", "below_range", "above_range", "market_data_error"])
def test_no_usable_price_after_the_model_call_is_no_price(tmp_path, change):
    s = Setup(tmp_path)
    s.data.options = {PUT: ("0.80", "0.90")}
    during_model_call(s, change)
    result = s.run("open", OPEN1)
    assert (result.status, result.orders, result.report["outcome"], result.report["symbol"]) == (
        "ok", (), "no_price", "XYZ")
    assert s.state() == {}
    assert s.data.chain_calls == []


def test_chain_market_data_error_at_open_is_no_contract(tmp_path):
    s = Setup(tmp_path)
    s.data.fail = {"chain"}
    result = s.run("open", OPEN1)
    assert (result.status, result.orders, result.report["outcome"]) == ("ok", (), "no_contract")


def test_no_settlement_bar_leaves_the_option_open_until_one_exists(tmp_path, caplog):
    s = Setup(tmp_path)
    open_put(s)
    s.data.options = {}
    result = s.run("checks", SETTLE1)
    assert (result.status, result.orders) == ("ok", ())
    assert PUT in s.held()
    assert f"no usable XYZ close for {PUT}" in caplog.text
    # Awaiting settlement: no buy-back is tried on an expired option, even at a tiny ask.
    s.data.options = {PUT: ("0.01", "0.02")}
    assert s.run("checks", SETTLE1 + timedelta(minutes=5)).orders == ()
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 25), "44.00")])
    s.run("checks", SETTLE1 + timedelta(minutes=10))
    assert s.held() == {"XYZ": (D(400), D("18000.00"))}


def test_settlement_market_data_error_lets_the_run_go_on(tmp_path, caplog):
    s = Setup(tmp_path)
    open_put(s)

    def down(*args, **kwargs):
        raise MarketDataError("bars down:\n<html>\r\n\t502 Bad Gateway\n</html>\n")

    s.data.daily_bars = down
    result = s.run("checks", SETTLE1)
    assert (result.status, result.orders) == ("ok", ())
    assert PUT in s.held()
    [message] = [r.getMessage() for r in caplog.records if "no settlement close" in r.getMessage()]
    assert message == (f"wheel: no settlement close for {PUT} expiring 2027-01-25:"
                       " bars down: <html> 502 Bad Gateway </html>; retried at the next run")


# ---- acceptance 8: rules enforced ----

def test_dry_run_with_a_due_option_changes_nothing(tmp_path):
    s = Setup(tmp_path)
    open_put(s)
    s.data.set_bars("XYZ", [close_bar(date(2027, 1, 25), "44.00")])
    s.clock.now = SETTLE1 + ONE_MINUTE
    before = dump(s.db, LEDGER_TABLES)
    result = s.runner.run_now(W, "checks")
    assert result.status == "ok"
    assert dump(s.db, LEDGER_TABLES) == before
    assert s.data.bar_calls == []


# ---- acceptance 9: the season's option limit ----

def test_a_different_option_stale_limit_is_used_by_the_strategy_and_the_ledger(tmp_path):
    season = dataclasses.replace(SEASON, stale_quote_seconds={**SEASON.stale_quote_seconds, "option": 60})
    s = Setup(tmp_path, season=season)
    s.clock.now = CHECK1
    s.set_cycles({"XYZ": {"started_at": utc_text(OPEN1), "phase": "put"}})
    s.data.options = {PUT: ("0.80", "0.90")}
    s.data.ages[PUT] = timedelta(seconds=61)
    assert s.run("checks", CHECK1).orders == ()  # 61 s is fresh under 1200 s, stale under 60 s
    s.data.ages[PUT] = timedelta(seconds=60)
    assert orders(s.run("checks", CHECK1 + timedelta(minutes=5))) == [(PUT, "option", "sell", 4, "filled")]


# ---- open: slots, picks and refusals ----

def test_five_cycles_mean_no_free_slot(tmp_path):
    s = Setup(tmp_path)
    s.clock.now = OPEN1
    s.set_cycles({u: {"started_at": utc_text(OPEN1), "phase": "put"} for u in ("A", "B", "C", "D", "E")})
    result = s.run("open", OPEN1)
    assert (result.orders, result.report["outcome"]) == ((), "no_free_slot")
    assert s.session.calls == [] and s.data.quote_calls == []


def test_refusals_then_a_valid_pick(tmp_path):
    s = Setup(tmp_path, replies=[reply("NOPE")])
    s.clock.now = OPEN1
    s.set_cycles({"QQQ": {"started_at": utc_text(OPEN1), "phase": "put"}})
    s.data.options = {PUT: ("0.80", "0.90")}
    result = s.run("open", OPEN1)
    assert [(r["seq"], r["reason"]) for r in result.rejections] == [(0, "unknown_symbol")]
    assert orders(result)[0][0] == PUT


def test_two_refused_picks_record_no_pick(tmp_path):
    for first, second, reasons in (
        ('{"symbol": 5}', reply("QQQ"), ["invalid_pick", "already_in_cycle"]),
        (reply("ABC"), reply("BIG"), ["not_eligible", "not_eligible"]),
    ):
        path = tmp_path / reasons[0] / reasons[1]
        path.mkdir(parents=True, exist_ok=True)
        s = Setup(path, replies=[first, second])
        s.clock.now = OPEN1
        s.set_cycles({"QQQ": {"started_at": utc_text(OPEN1), "phase": "put"}})
        result = s.run("open", OPEN1)
        assert [r["reason"] for r in result.rejections] == reasons
        assert (result.status, result.orders, result.report["outcome"]) == ("ok", (), "no_pick")
        assert set(s.state()) == {"QQQ"}


def test_no_llm_client_is_a_run_error(tmp_path):
    s = Setup(tmp_path, llm=False)
    result = s.run("open", OPEN1)
    assert result.status == "error" and "no LLM client" in result.error


def test_prompt_is_deterministic_and_complete():
    w = Wheel()
    args = (datetime(2027, 1, 11, 9, 40, tzinfo=NEW_YORK), ["QQQ"], ["KO", "XYZ"], D("20000.00"))
    text = w.prompt(*args)
    assert text == w.prompt(*args)
    for part in ("Monday 2027-01-11 09:40 New York time (EST)", "QQQ", "$20,000.00", "$20.00 to $150.00",
                 "about 10% below", "about 14 days", "Contracts = floor($20,000.00 / (strike x 100))",
                 "50% of the premium", "about 10% above", "until the shares are called away",
                 "The engine sets every price", "KO, XYZ", '{"symbol": "XXXX", "reason": "one sentence"}',
                 "active options chain", "earnings"):
        assert part in text, part
    assert "{{" not in text and "{{" not in w.system_template


# ---- checks ordering and selection ----

def test_checks_order_closes_then_sells_then_stock(tmp_path):
    s = Setup(tmp_path)
    s.clock.now = CHECK1
    s.seed_put("QQQ270125P00090000", 2, bid="1.00")  # premium 200.00
    s.seed_stock("ABC", 30)
    s.set_cycles({"ABC": {"started_at": utc_text(OPEN1), "phase": "call"},
                  "QQQ": {"started_at": utc_text(OPEN1), "phase": "put"},
                  "XYZ": {"started_at": utc_text(OPEN1), "phase": "put"}})
    s.data.options = {"QQQ270125P00090000": ("0.40", "0.50"), PUT: ("0.80", "0.90")}
    result = s.run("checks", CHECK1)
    assert [(o["symbol"], o["side"]) for o in result.orders] == [
        ("QQQ270125P00090000", "buy"), (PUT, "sell"), ("ABC", "sell")]
    assert [o["reason"] for o in result.report["orders"]] == ["close_50", "sell_put", "sell_leftover"]


def test_no_cycle_means_no_market_data_call(tmp_path):
    s = Setup(tmp_path)
    assert s.run("checks", CHECK1).orders == ()
    assert s.data.quote_calls == [] and s.data.chain_calls == []
    assert s.runner.run_report(s.runner.runs(W)[0]["id"]) is None


def chain(*rows, at):
    return {symbol: Quote(symbol, "option", (D(b) + D(a)) / 2, D(b), D(a), at, "fake") for symbol, b, a in rows}


def test_select_contract_rules():
    calendar = MarketCalendar()
    today = date(2027, 1, 11)
    now = datetime(2027, 1, 11, 15, 0, tzinfo=UTC)
    pick = {"underlying": "XYZ", "kind": "put", "target": D(45), "price": D(50), "today": today,
            "calendar": calendar, "now": now, "stale_seconds": 1200}
    rows = chain(("XYZ270125P00045000", "0.8", "0.9"), ("XYZ270122P00045000", "0.8", "0.9"),
                 ("XYZ270129P00045000", "0.8", "0.9"), at=now)
    assert select_contract(rows, **pick)[0] == "XYZ270125P00045000"  # 14 days
    rows = chain(("XYZ270122P00045000", "0.8", "0.9"), ("XYZ270128P00045000", "0.8", "0.9"), at=now)
    assert select_contract(rows, **pick)[0] == "XYZ270122P00045000"  # 11 and 17 tie: the sooner
    rows = chain(("XYZ270125P00044000", "0.8", "0.9"), ("XYZ270125P00046000", "0.8", "0.9"), at=now)
    assert select_contract(rows, **pick)[0] == "XYZ270125P00044000"  # put tie: the lower strike
    calls = chain(("XYZ270125C00044000", "0.8", "0.9"), ("XYZ270125C00046000", "0.8", "0.9"), at=now)
    assert select_contract(calls, **{**pick, "kind": "call", "price": None})[0] == "XYZ270125C00046000"
    assert select_contract(chain(("XYZ270125P00050000", "0.8", "0.9"), at=now),
                           **{**pick, "target": D(48)}) is None  # a put not below the price
    for symbol in ("XYZ1270125P00045000", "XYZ270125C00045000", "XYZ270118P00045000",  # adjusted, call, holiday
                   "XYZ270117P00045000", "XYZ270202P00045000", "XYZ270125P00042000", "XYZ270125P00047500",
                   "XYZ280103P00045000"):  # out of window, out of band, outside the calendar
        today_pick = {**pick, "today": date(2027, 12, 20)} if symbol.startswith("XYZ28") else pick
        assert select_contract(chain((symbol, "0.8", "0.9"), at=now), **today_pick) is None, symbol
    assert select_contract(chain(("XYZ270125P00045000", "0.8", "0.9"), at=now - timedelta(seconds=1201)),
                           **pick) is None
    assert select_contract({}, **pick) is None


def test_expiries_past_the_calendar_open_nothing_at_the_season_end(tmp_path):
    s = Setup(tmp_path)
    s.data.options = {"XYZ280110P00045000": ("0.80", "0.90"), "XYZ271231P00045000": ("0.80", "0.90")}
    result = s.run("open", datetime(2027, 12, 27, 9, 40, tzinfo=NEW_YORK))
    assert result.report["outcome"] == "no_contract"
