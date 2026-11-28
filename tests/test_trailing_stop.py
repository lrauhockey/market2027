import dataclasses
import json
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from engine.ledger import Ledger, OrderRequest
from engine.schedule import slots
from engine.strategy import StateStore, _decode
from llm.client import LLMClient
from llm.errors import LLMTimeoutError
from marketdata.base import MarketDataError, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar
from marketdata.universe import load_universe
from strategies.trailing_stop import TrailingStop, rules
from strategies.trailing_stop.rules import Ladder, check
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

T = "trailing-stop"
D = Decimal
SIZES = {"add_15": 5000, "add_20": 8000}
PICK = datetime(2027, 1, 4, 9, 35, tzinfo=NEW_YORK)  # a Monday
NEXT_PICK = datetime(2027, 1, 11, 9, 35, tzinfo=NEW_YORK)
ONE_MINUTE = timedelta(minutes=1)
FLAT = dataclasses.replace(SEASON, slippage_bps={"stock": 0, "crypto": 25})  # entry = quote price
LEDGER_TABLES = ("cash", "positions", "orders", "fills", "cash_journal", "strategy_state")


def at(ladder_price, price, **ladder):
    return check(Ladder(D(ladder_price), **ladder), D(price), **SIZES)


def outcome(step):
    return step.action, step.reason, step.notional


# ---- rules.check: priority ----

def test_each_threshold_fires_at_its_level():
    base = Ladder(D(100))
    assert at(100, 75) == rules.Step("sell_all", "hard_exit", None, base)
    assert at(100, 80) == rules.Step("add", "add_20", 8000, base)
    assert at(100, 85) == rules.Step("add", "add_15", 5000, base)
    assert at(100, 90) == rules.Step("sell_all", "stop_loss", None, base)
    assert at(100, 110) == rules.Step("hold", "trail_start", None, Ladder(D(100), trailing=True, high=D(110)))
    assert at(100, 100) == rules.Step("hold", "hold", None, base)


def test_just_inside_a_threshold_does_not_fire_it():
    assert outcome(at(100, "75.01")) == ("add", "add_20", 8000)
    assert outcome(at(100, "80.01")) == ("add", "add_15", 5000)
    assert outcome(at(100, "85.01")) == ("sell_all", "stop_loss", None)
    assert outcome(at(100, "90.01")) == ("hold", "hold", None)
    assert at(100, "109.99") == rules.Step("hold", "hold", None, Ladder(D(100)))


def test_constants():
    assert (rules.HARD_EXIT, rules.ADD_20_AT, rules.ADD_15_AT, rules.STOP_LOSS, rules.TRAIL_START,
            rules.TRAIL_GAP) == (D("0.25"), D("0.20"), D("0.15"), D("0.10"), D("0.10"), D("0.05"))
    assert all(isinstance(c, Decimal) for c in (rules.HARD_EXIT, rules.TRAIL_GAP))


# ---- rules.check: gaps ----

def test_gaps_apply_one_rule_per_check():
    assert outcome(at(100, 70)) == ("sell_all", "hard_exit", None)
    assert outcome(at(100, 78)) == ("add", "add_20", 8000)
    assert outcome(at(100, 78, added_20=True)) == ("add", "add_15", 5000)
    assert outcome(at(100, 78, added_15=True, added_20=True)) == ("hold", "hold", None)
    assert outcome(at(100, 88, added_15=True)) == ("hold", "hold", None)
    assert outcome(at(100, 88, added_20=True)) == ("hold", "hold", None)
    assert outcome(at(100, 89)) == ("sell_all", "stop_loss", None)
    assert outcome(at(100, 70, trailing=True, high=D(120))) == ("sell_all", "hard_exit", None)
    gap = at(100, 88, trailing=True, high=D(120))
    assert outcome(gap) == ("sell_all", "trailing_stop", None)
    assert gap.ladder == Ladder(D(100), trailing=True, high=D(120))


def test_adds_happen_once():
    for price in range(70, 111):
        for added_15 in (False, True):
            for added_20 in (False, True):
                step = at(100, price, added_15=added_15, added_20=added_20)
                assert not (added_20 and step.reason == "add_20")
                assert not (added_15 and step.reason == "add_15")
                # check never marks an add done
                assert (step.ladder.added_15, step.ladder.added_20) == (added_15, added_20)


def test_add_sizes_are_parameters():
    step = check(Ladder(D(100)), D(80), add_15=D("25.00"), add_20=D("40.00"))
    assert outcome(step) == ("add", "add_20", D("40.00"))
    assert outcome(check(Ladder(D(100), added_20=True), D(80), add_15=D("25.00"), add_20=D("40.00"))) == (
        "add", "add_15", D("25.00"))


# ---- rules.check: trailing ----

def test_trailing_sequence():
    step = at(100, 110)
    assert outcome(step) == ("hold", "trail_start", None)
    assert step.ladder == Ladder(D(100), trailing=True, high=D(110))
    step = check(step.ladder, D(115), **SIZES)
    assert outcome(step) == ("hold", "trailing", None) and step.ladder.high == 115
    step = check(step.ladder, D("109.26"), **SIZES)
    assert outcome(step) == ("hold", "trailing", None) and step.ladder.high == 115
    step = check(step.ladder, D("109.25"), **SIZES)
    assert outcome(step) == ("sell_all", "trailing_stop", None)


def test_trailing_ignores_adds_and_the_stop_loss():
    for price in ("80", "85", "90"):
        assert outcome(at(100, price, trailing=True, high=D("80"))) == ("hold", "trailing", None)


# ---- rules.check: inputs ----

@pytest.mark.parametrize("field", ["price", "entry_price", "add_15", "add_20", "high"])
@pytest.mark.parametrize("value, error", [
    (100.0, TypeError), ("100", TypeError), (True, TypeError), (None, TypeError),
    (0, ValueError), (-1, ValueError), (D(0), ValueError), (D("-0.01"), ValueError),
    (D("NaN"), ValueError), (D("sNaN"), ValueError), (D("Infinity"), ValueError), (D("-Infinity"), ValueError),
])
def test_bad_inputs_raise(field, value, error):
    args = {"price": D(100), "add_15": D(5000), "add_20": D(8000)}
    ladder = {"entry_price": D(100), "trailing": True, "high": D(110)}
    if field in ladder:
        ladder[field] = value
    else:
        args[field] = value
    if field == "high" and value is None:
        error = ValueError
    with pytest.raises(error):
        check(Ladder(**ladder), args.pop("price"), **args)


def test_trailing_without_high_raises_and_ints_are_accepted():
    with pytest.raises(ValueError):
        check(Ladder(D(100), trailing=True), D(100), **SIZES)
    with pytest.raises(TypeError):
        check({"entry_price": D(100)}, D(100), **SIZES)
    assert outcome(check(Ladder(100), 80, add_15=5000, add_20=8000)) == ("add", "add_20", 8000)


# ---- strategy fakes ----

class Market(FreshQuotes):
    """Quotes stamped with the clock's time minus `ages[symbol]`; calls counted.

    Call number n (0-based) in `stale_calls` gets quotes an hour old.
    """

    def __init__(self, clock, prices):
        super().__init__(clock, prices)
        self.ages = {}
        self.stale_calls = set()
        self.quote_calls = []

    def latest_quotes(self, symbols, asset_class):
        old = len(self.quote_calls) in self.stale_calls
        self.quote_calls.append(tuple(symbols))
        return {s: Quote(s, asset_class, D(self.prices[s]), None, None,
                         self.clock() - (timedelta(hours=1) if old else self.ages.get(s, timedelta(0))), "fake")
                for s in symbols if s in self.prices}


class Setup:
    def __init__(self, tmp_path, replies=(), season=FLAT, prices=None, now=PICK + ONE_MINUTE):
        self.db = make_db(tmp_path, season)
        self.season = season
        self.clock = FakeClock(now)
        self.data = Market(self.clock, prices or {"AAPL": "100.00", "MSFT": "50.00", "AAMI": "20.00"})
        self.session = FakeSession(*replies)
        self.client = LLMClient(fake_models(tmp_path), keys=KEYS, session=self.session)
        self.runner = make_runner(self.db, [TrailingStop()], self.clock, self.data, season, lambda: self.client)

    def run(self, schedule, slot_at, late=ONE_MINUTE):
        self.clock.now = slot_at + late
        return self.runner.run_slot(T, schedule, slot_at)

    def check_at(self, minutes_after_pick, **prices):
        self.data.prices.update(prices)
        return self.run("checks", PICK + timedelta(minutes=minutes_after_pick))

    def ledger(self):
        return Ledger(self.db, self.season, MarketCalendar(), self.clock)

    def account(self):
        led = self.ledger()
        try:
            return led.cash(T), led.positions(T), led.fills(T)
        finally:
            led.close()

    def seed(self, symbol, quantity, price):
        """A holding bought outside the strategy (adopted at its average cost)."""
        self.data.prices.setdefault(symbol, price)
        led = self.ledger()
        try:
            result = led.submit(OrderRequest(T, f"seed:{symbol}", symbol, "stock", "buy", quantity=quantity),
                                Quote(symbol, "stock", D(price), None, None, self.clock(), "fake"))
            assert result.status == "filled"
        finally:
            led.close()

    def state(self, key):
        led = self.ledger()
        try:
            row = led.conn.execute("SELECT value FROM strategy_state WHERE competitor_id = ? AND key = ?",
                                   (T, key)).fetchone()
        finally:
            led.close()
        return None if row is None else _decode(json.loads(row[0]))

    def set_state(self, key, value):
        conn = sqlite3.connect(self.db)
        try:
            store = StateStore(conn, T, self.clock)
            store.set(key, value)
            store.write()
            conn.commit()
        finally:
            conn.close()

    def prompts(self):
        return [c["json"]["messages"][0]["content"] for c in self.session.calls]


def reply(symbol, reason="steady earnings"):
    return json.dumps({"symbol": symbol, "reason": reason})


def orders(result):
    return [(o["symbol"], o["side"], o["quantity"], o["notional_cents"], o["status"]) for o in result.orders]


def refused(result):
    return [(r["seq"], r["reason"], json.loads(r["item"])) for r in result.rejections]


def ladder(entry, added_15=False, added_20=False, trailing=False, high=None):
    return {"entry_price": D(entry), "added_15": added_15, "added_20": added_20, "trailing": trailing,
            "high": None if high is None else D(high)}


# ---- schedules and registration ----

def test_schedules():
    pick, checks = TrailingStop().schedules
    calendar = MarketCalendar()
    jan = slots(pick, calendar, datetime(2027, 1, 1, tzinfo=NEW_YORK), datetime(2027, 2, 1, tzinfo=NEW_YORK))
    jan = [s.astimezone(NEW_YORK).strftime("%a %Y-%m-%d %H:%M") for s in jan]
    assert jan == ["Mon 2027-01-04 09:35", "Mon 2027-01-11 09:35", "Tue 2027-01-19 09:35", "Mon 2027-01-25 09:35"]

    def on(schedule, day):
        start = datetime.combine(day, datetime.min.time(), tzinfo=NEW_YORK)
        return [s.astimezone(NEW_YORK).strftime("%H:%M") for s in slots(schedule, calendar, start,
                                                                        start + timedelta(days=1))]

    full = on(checks, date(2027, 1, 4))
    assert len(full) == 78 and (full[0], full[1], full[-1]) == ("09:30", "09:35", "15:55")
    assert on(checks, date(2027, 11, 26))[-1] == "12:55"
    assert on(pick, date(2027, 11, 26)) == [] and on(pick, date(2027, 11, 22)) == ["09:35"]
    for day in (date(2027, 1, 9), date(2027, 1, 10), date(2027, 1, 18)):
        assert on(pick, day) == [] and on(checks, day) == []


def test_strategy_identity():
    s = TrailingStop()
    assert (s.id, s.slot) == ("trailing-stop", "picker")
    assert s.symbols[:3] == ("MMM", "AOS", "ABT")
    assert len(s.symbols) == len(set(load_universe("sp500")) | set(load_universe("small_mid")))


def test_strategies_never_read_a_season_file():
    found = subprocess.run(["grep", "-rnE", "--include=*.py", r"load_season|season(-dev)?\.toml", "strategies/"],
                           check=False, cwd=ROOT, capture_output=True, text=True)
    assert found.stdout == ""


def test_list_shows_trailing_stop_implemented(tmp_path):
    db = make_db(tmp_path)
    out = subprocess.run([sys.executable, "scripts/run_strategy.py", "--list", "--db", str(db)],
                         check=False, cwd=ROOT, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "trailing-stop implemented" in out.stdout.splitlines()


# ---- weekly pick ----

def test_pick_buys_20_percent_and_the_entry_is_the_fill_price(tmp_path):
    s = Setup(tmp_path, [reply("AAPL")], season=SEASON)
    result = s.run("pick", PICK)
    assert result.status == "ok"
    assert orders(result) == [("AAPL", "buy", None, 2000000, "filled")]
    assert s.state("pending") == [{"order_key": f"{T}:{result.run_id}:0", "symbol": "AAPL", "kind": "entry"}]
    _cash, [position], [fill] = s.account()
    assert fill["price"] == D("100.00") * D("1.0005") and position["quantity"] == 199
    # 90.04 is not 10% under the quote (90.00) but is under the fill price (90.045).
    assert s.check_at(5, AAPL="90.05").orders == ()
    assert s.state("ladders") == {"AAPL": ladder(fill["price"])} and s.state("pending") == []
    result = s.check_at(10, AAPL="90.04")
    assert orders(result) == [("AAPL", "sell", 199, None, "filled")]
    s.check_at(15)
    assert s.state("ladders") == {} and s.account()[1] == []


def test_prompt(tmp_path):
    s = Setup(tmp_path, [reply("AAPL")], prices={"AAPL": "100.00", "MSFT": "50.00", "AAMI": "20.00",
                                                   "BRK.B": "400.00"})
    s.data.ages = {"BRK.B": timedelta(seconds=301)}
    s.seed("MSFT", 10, "50.00")
    s.run("pick", PICK)
    [prompt] = s.prompts()
    assert prompt.startswith("Decision time: Monday 2027-01-04 09:35 New York time (EST)\n")
    assert "## Held symbols (do not pick these)\nMSFT\n" in prompt
    assert "## Symbols you can pick\nAAPL, AAMI\n" in prompt
    assert "The buy is $20,000.00 " in prompt and "At most 3 positions" in prompt
    for text in ("every 5 minutes", "25% or more below the entry: sell all", "20% or more below the entry: buy $8,000.00 more (once)",
                 "15% or more below the entry: buy $5,000.00 more (once)",
                 "10% or more below the entry, with no add made: sell all",
                 "10% or more above the entry: start trailing 5% below", "liquid mid or large cap",
                 "Long only", "The engine sets every price", '{"symbol": "XXXX", "reason": "one sentence"}'):
        assert text in prompt, text
    for word in (T, "picker", "claude", "anthropic"):
        assert word not in prompt.lower()
    # Identical inputs give identical text.
    again = TrailingStop().prompt(PICK, ["MSFT"], ["AAPL", "AAMI"], D("20000.00"), D("5000.00"), D("8000.00"))
    assert again == prompt


def test_no_holdings_prompt_says_none(tmp_path):
    s = Setup(tmp_path, [reply("AAPL")])
    s.run("pick", PICK)
    assert "## Held symbols (do not pick these)\nnone\n" in s.prompts()[0]


def test_unknown_first_pick_then_a_valid_one(tmp_path):
    s = Setup(tmp_path, [reply("ZZZZ"), reply(" aapl ")])
    result = s.run("pick", PICK)
    assert result.status == "ok"
    assert orders(result) == [("AAPL", "buy", None, 2000000, "filled")]
    assert refused(result) == [(0, "unknown_symbol", {"symbol": "ZZZZ", "reason": "steady earnings"})]
    assert len(s.session.calls) == 2


def test_two_refused_picks_skip_the_week(tmp_path):
    s = Setup(tmp_path, [reply("MSFT"), reply("AAMI")])
    s.seed("MSFT", 10, "50.00")
    s.data.ages = {"AAMI": timedelta(seconds=301)}
    result = s.run("pick", PICK)
    assert (result.status, result.orders) == ("ok", ())
    assert [(r[0], r[1]) for r in refused(result)] == [(0, "already_held"), (1, "no_data")]
    assert len(s.session.calls) == 2
    assert s.state("pending") == []


def test_free_text_is_never_read_as_a_ticker(tmp_path):
    s = Setup(tmp_path, ["I pick AAPL", "I pick AAPL"])
    result = s.run("pick", PICK)
    assert (result.status, result.orders, result.rejections) == ("ok", (), ())
    assert len(s.session.calls) == 2 and s.account()[1] == []


@pytest.mark.parametrize("bad", [{"symbol": 123}, {"ticker": "AAPL"}, {"symbol": None}, {"symbol": ["AAPL"]}])
def test_a_reply_without_a_str_symbol_is_an_invalid_pick(tmp_path, bad):
    s = Setup(tmp_path, [json.dumps(bad), reply("MSFT")])
    result = s.run("pick", PICK)
    assert refused(result) == [(0, "invalid_pick", bad)]
    assert orders(result) == [("MSFT", "buy", None, 2000000, "filled")]


def test_a_price_in_the_reply_is_ignored(tmp_path):
    s = Setup(tmp_path, ['{"symbol": "AAPL", "price": 1.5, "reason": "x"}'])
    result = s.run("pick", PICK)
    assert orders(result) == [("AAPL", "buy", None, 2000000, "filled")]
    assert s.account()[2][0]["price"] == D("100.00")


def test_three_holdings_mean_no_model_and_no_quote_call(tmp_path):
    s = Setup(tmp_path)
    for symbol in ("AAPL", "MSFT", "AAMI"):
        s.seed(symbol, 10, "10.00")
    result = s.run("pick", PICK)
    assert (result.status, result.orders) == ("ok", ())
    assert s.session.calls == [] and s.data.quote_calls == []
    assert set(s.state("ladders")) == {"AAPL", "MSFT", "AAMI"}


def test_two_holdings_leave_them_out_of_the_list(tmp_path):
    s = Setup(tmp_path, [reply("AAMI")], prices={"AAPL": "100.00", "MSFT": "50.00", "AAMI": "20.00",
                                                   "NVDA": "10.00"})
    s.seed("AAPL", 10, "100.00")
    s.seed("MSFT", 10, "50.00")
    result = s.run("pick", PICK)
    assert len(s.session.calls) == 1
    assert "## Symbols you can pick\nNVDA, AAMI\n" in s.prompts()[0]
    assert orders(result) == [("AAMI", "buy", None, 2000000, "filled")]
    assert s.data.quote_calls[0] == TrailingStop().symbols


def test_no_eligible_symbol_means_no_model_call(tmp_path):
    s = Setup(tmp_path, prices={"AAPL": "100.00"})
    s.data.ages = {"AAPL": timedelta(seconds=301)}
    assert s.run("pick", PICK).orders == () and s.session.calls == []


def test_pick_with_cash_below_the_initial_size_makes_no_call(tmp_path):
    s = Setup(tmp_path)
    s.seed("MSFT", 1601, "50.00")  # $80,050: $19,950 cash left
    result = s.run("pick", PICK)
    assert (result.status, result.orders) == ("ok", ()) and s.session.calls == [] and s.data.quote_calls == []


def test_llm_failures_make_the_run_error(tmp_path):
    s = Setup(tmp_path, [LLMTimeoutError("slow"), LLMTimeoutError("slow")])
    before = dump(s.db, LEDGER_TABLES)
    result = s.run("pick", PICK)
    assert result.status == "error" and result.error.startswith("LLMTimeoutError")
    assert dump(s.db, LEDGER_TABLES) == before
    s.runner.llm = None
    result = s.run("pick", NEXT_PICK)
    assert result.status == "error" and "no LLM client" in result.error


def test_market_data_errors_make_the_run_error(tmp_path):
    s = Setup(tmp_path, [reply("AAPL")])
    s.seed("AAPL", 10, "100.00")

    def down(symbols, asset_class):
        raise MarketDataError("quotes down")

    s.data.latest_quotes = down
    for schedule, slot_at in (("pick", PICK), ("checks", PICK + timedelta(minutes=5))):
        result = s.run(schedule, slot_at)
        assert (result.status, result.orders) == ("error", ()) and result.error.startswith("MarketDataError")
    assert s.session.calls == [] and s.state("ladders") is None


def test_dry_run_pick(tmp_path):
    s = Setup(tmp_path, [reply("AAPL")])
    before = dump(s.db, LEDGER_TABLES)
    result = s.runner.run_now(T, "pick")
    assert result.status == "ok"
    assert orders(result) == [("AAPL", "buy", None, 2000000, "dry_run")]
    assert len(s.session.calls) == 1
    assert dump(s.db, LEDGER_TABLES) == before


# ---- sizes and season values ----

def test_sizes_follow_starting_cash_and_the_account_season(tmp_path):
    season = dataclasses.replace(SEASON, starting_cash=D("50000.00"), slippage_bps={"stock": 50, "crypto": 25},
                                 stale_quote_seconds={"stock": 600, "crypto": 300})
    s = Setup(tmp_path, [reply("AAPL")], season=season)
    s.data.ages = {"MSFT": timedelta(seconds=500), "AAMI": timedelta(seconds=601)}
    result = s.run("pick", PICK, late=timedelta(0))
    assert "## Symbols you can pick\nAAPL, MSFT\n" in s.prompts()[0]
    assert "buy $4,000.00 more" in s.prompts()[0] and "buy $2,500.00 more" in s.prompts()[0]
    assert orders(result) == [("AAPL", "buy", None, 1000000, "filled")]
    entry = s.account()[2][0]["price"]
    assert entry == D("100.50")
    assert TrailingStop.sizes(D("50000.00")) == (D("10000.00"), D("2500.00"), D("4000.00"))
    assert TrailingStop.sizes(D("100000.01")) == (D("20000.00"), D("5000.00"), D("8000.00"))
    # The add is $4,000 (8%), and the share estimate uses the 50 bps slippage.
    result = s.check_at(5, AAPL="80.40")
    assert orders(result) == [("AAPL", "buy", None, 400000, "filled")]


# ---- checks ----

def held_aapl(tmp_path, price="100.00", **kw):
    s = Setup(tmp_path, [reply("AAPL")], **kw)
    s.data.prices["AAPL"] = price
    assert orders(s.run("pick", PICK))[0][-1] == "filled"
    return s


def test_add_fills_once(tmp_path):
    s = held_aapl(tmp_path)
    result = s.check_at(5, AAPL="80.00")
    assert orders(result) == [("AAPL", "buy", None, 800000, "filled")]
    assert s.state("pending") == [{"order_key": f"{T}:{result.run_id}:0", "symbol": "AAPL", "kind": "add_20"}]
    assert s.state("ladders")["AAPL"]["added_20"] is False  # not done until its fill is seen
    # The next check sees the fill. 80 is also under -15%, so that add comes next, not a second add_20.
    result = s.check_at(10, AAPL="80.00")
    assert s.state("ladders")["AAPL"] == ladder("100.00", added_20=True)
    assert orders(result) == [("AAPL", "buy", None, 500000, "filled")]
    for minutes in (15, 20, 25, 30):
        assert s.check_at(minutes, AAPL="80.00").orders == ()
    assert s.state("ladders")["AAPL"] == ladder("100.00", added_15=True, added_20=True)
    assert s.account()[1][0]["quantity"] == 200 + 100 + 62
    # With an add made, -10% does not sell; -25% from the first entry does.
    assert s.check_at(35, AAPL="89.00").orders == ()
    assert orders(s.check_at(40, AAPL="75.00")) == [("AAPL", "sell", 362, None, "filled")]


def test_a_rejected_add_is_tried_again(tmp_path):
    s = held_aapl(tmp_path)
    s.data.stale_calls = {len(s.data.quote_calls) + 1}  # fresh for the check, stale at submit
    result = s.check_at(5, AAPL="80.00")
    assert [(o["status"], o["reject_reason"]) for o in result.orders] == [("rejected", "stale_quote")]
    assert orders(s.check_at(10, AAPL="80.00")) == [("AAPL", "buy", None, 800000, "filled")]
    assert s.state("ladders")["AAPL"]["added_20"] is False
    s.check_at(15, AAPL="85.00")
    assert s.state("ladders")["AAPL"]["added_20"] is True


def test_trailing_high_is_saved_and_the_breach_sells_everything(tmp_path):
    s = held_aapl(tmp_path)
    assert s.check_at(5, AAPL="110.00").orders == ()
    assert s.state("ladders")["AAPL"] == ladder("100.00", trailing=True, high="110.00")
    s.check_at(10, AAPL="115.00")
    assert s.state("ladders")["AAPL"]["high"] == D("115.00")
    s.check_at(15, AAPL="112.00")
    assert s.state("ladders")["AAPL"]["high"] == D("115.00")
    assert s.check_at(20, AAPL="109.26").orders == ()
    result = s.check_at(25, AAPL="109.25")
    assert orders(result) == [("AAPL", "sell", 200, None, "filled")]
    s.check_at(30)
    assert s.state("ladders") == {}


def test_a_stale_quote_leaves_the_ladder_alone(tmp_path):
    s = held_aapl(tmp_path)
    s.check_at(5, AAPL="110.00")
    s.data.ages = {"AAPL": timedelta(seconds=301)}
    assert s.check_at(10, AAPL="150.00").orders == ()
    assert s.check_at(15, AAPL="70.00").orders == ()
    assert s.state("ladders")["AAPL"]["high"] == D("110.00")
    s.data.prices.pop("AAPL")
    s.data.ages = {}
    assert s.check_at(20).orders == ()


def test_no_holdings_means_no_quote_call(tmp_path):
    s = Setup(tmp_path)
    result = s.check_at(5)
    assert (result.status, result.orders) == ("ok", ()) and s.data.quote_calls == []


def test_add_without_enough_cash_is_not_placed(tmp_path):
    s = held_aapl(tmp_path)
    s.seed("MSFT", 1460, "50.00")  # leaves $7,000 cash: less than the $8,000 add
    assert s.check_at(5, AAPL="80.00", MSFT="50.00").orders == ()
    assert s.state("ladders")["AAPL"] == ladder("100.00") and s.state("pending") == []
    # The $5,000 add is not tried while the -20% add is due: one rule per check.
    assert s.check_at(10, AAPL="80.00").orders == ()


def test_add_buying_no_whole_share_is_not_placed(tmp_path):
    s = Setup(tmp_path, prices={"BIG": "15000.00"})
    s.seed("BIG", 1, "15000.00")
    assert s.check_at(5, BIG="12000.00").orders == ()
    assert s.state("ladders")["BIG"] == ladder("15000.00")
    assert s.state("pending") == []


def test_sells_come_before_buys_and_keys_use_the_final_index(tmp_path):
    s = Setup(tmp_path, prices={"AAPL": "100.00", "MSFT": "100.00", "NVDA": "100.00"})
    for symbol in ("AAPL", "MSFT", "NVDA"):
        s.seed(symbol, 10, "100.00")
    result = s.check_at(5, AAPL="80.00", MSFT="70.00", NVDA="85.00")
    assert orders(result) == [("MSFT", "sell", 10, None, "filled"), ("AAPL", "buy", None, 800000, "filled"),
                              ("NVDA", "buy", None, 500000, "filled")]
    assert s.state("pending") == [
        {"order_key": f"{T}:{result.run_id}:1", "symbol": "AAPL", "kind": "add_20"},
        {"order_key": f"{T}:{result.run_id}:2", "symbol": "NVDA", "kind": "add_15"}]
    s.check_at(10)
    assert s.state("ladders") == {"AAPL": ladder("100.00", added_20=True), "NVDA": ladder("100.00", added_15=True)}


# ---- reconciliation ----

def test_a_rejected_entry_leaves_no_ladder(tmp_path):
    s = Setup(tmp_path, [reply("AAPL")])
    s.data.stale_calls = {1}  # the pick's quotes are fresh, the submit's are stale
    result = s.run("pick", PICK)
    assert [(o["status"], o["reject_reason"]) for o in result.orders] == [("rejected", "stale_quote")]
    s.check_at(5)
    assert s.state("ladders") == {} and s.state("pending") == []


def test_a_pending_key_for_another_symbol_is_dropped(tmp_path):
    s = Setup(tmp_path, [reply("AAPL")])
    pick_run = s.run("pick", PICK).run_id
    key = f"{T}:{pick_run}:0"  # the AAPL entry buy
    s.set_state("pending", [{"order_key": key, "symbol": "MSFT", "kind": "entry"},
                            {"order_key": f"{T}:999:0", "symbol": "AAPL", "kind": "entry"}])
    s.check_at(5)
    assert s.state("ladders") == {"AAPL": ladder("100.00")}  # adopted, not entered from MSFT's key
    assert s.state("pending") == []


def test_an_unmanaged_holding_is_adopted_at_average_cost(tmp_path):
    s = Setup(tmp_path, season=SEASON)
    s.seed("MSFT", 10, "50.00")
    s.check_at(5)
    average = s.account()[1][0]["average_cost"]
    assert average == D("50.025")
    assert s.state("ladders") == {"MSFT": ladder(average)}


def test_other_asset_classes_are_ignored(tmp_path):
    s = Setup(tmp_path)
    s.clock.now = PICK + ONE_MINUTE
    led = s.ledger()
    try:
        led.submit(OrderRequest(T, "seed:btc", "BTC/USD", "crypto", "buy", quantity=D("0.1")),
                   Quote("BTC/USD", "crypto", D("50000"), None, None, s.clock(), "fake"))
    finally:
        led.close()
    assert s.account()[1][0]["asset_class"] == "crypto"
    assert s.check_at(5).orders == () and s.data.quote_calls == []
    assert s.state("ladders") == {}


# ---- checks report ----

def stored_reports(s):
    conn = sqlite3.connect(s.db)
    try:
        return conn.execute("SELECT run_id FROM run_reports ORDER BY run_id").fetchall()
    finally:
        conn.close()


def test_checks_report_gives_each_order_its_rule_reason(tmp_path):
    s = Setup(tmp_path, prices={"AAPL": "100.00", "MSFT": "100.00"})
    for symbol in ("AAPL", "MSFT"):
        s.seed(symbol, 10, "100.00")
    result = s.check_at(5, AAPL="80.00", MSFT="89.00")
    assert orders(result) == [("MSFT", "sell", 10, None, "filled"), ("AAPL", "buy", None, 800000, "filled")]
    assert result.report == {"kind": "checks", "orders": [
        {"seq": 0, "symbol": "MSFT", "reason": "stop_loss"}, {"seq": 1, "symbol": "AAPL", "reason": "add_20"}]}
    assert s.runner.run_report(result.run_id) == result.report


def test_checks_report_names_hard_exit_and_trailing_stop(tmp_path):
    s = Setup(tmp_path, prices={"AAPL": "100.00", "MSFT": "100.00"})
    for symbol in ("AAPL", "MSFT"):
        s.seed(symbol, 10, "100.00")
    s.check_at(5, AAPL="110.00")
    result = s.check_at(10, AAPL="104.00", MSFT="75.00")
    assert [(o["seq"], o["symbol"], o["reason"]) for o in result.report["orders"]] == [
        (0, "AAPL", "trailing_stop"), (1, "MSFT", "hard_exit")]


def test_checks_with_no_order_store_no_report(tmp_path):
    s = held_aapl(tmp_path)
    before = stored_reports(s)
    result = s.check_at(5, AAPL="101.00")
    assert (result.status, result.orders, result.report) == ("ok", (), None)
    assert stored_reports(s) == before


def test_dry_checks_store_the_report(tmp_path):
    s = Setup(tmp_path, prices={"AAPL": "100.00"})
    s.seed("AAPL", 10, "100.00")
    s.data.prices["AAPL"] = "89.00"
    s.clock.now = PICK + timedelta(minutes=6)
    result = s.runner.run_now(T, "checks")
    assert [o["status"] for o in result.orders] == ["dry_run"]
    assert s.runner.run_report(result.run_id) == {"kind": "checks", "orders": [
        {"seq": 0, "symbol": "AAPL", "reason": "stop_loss"}]}
