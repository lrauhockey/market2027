import dataclasses
import importlib.metadata
import json
import math
import subprocess
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

import config
from engine.ledger import Ledger, OrderRequest
from engine.registry import build_registry
from engine.schedule import slots
from marketdata import sec
from marketdata.base import Bar, MarketDataError, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar
from marketdata.universe import load_universe
from strategies import oversold
from strategies.oversold import Oversold, indicators
from strategies.oversold.indicators import Analysis, analyze, ema, williams_r
from strategies.oversold.quality import BuffettFilter, QualityResult, pass_all
from tests.runner_fakes import ROOT, SEASON, FakeClock, dump, make_db, make_runner
from tests.sec_fakes import FakeSession, fixture

O = "oversold"
D = Decimal
CAL = MarketCalendar()
FLAT = dataclasses.replace(SEASON, slippage_bps={"stock": 0, "crypto": 25})  # fill = quote price
SCAN = datetime(2027, 1, 4, 9, 45, tzinfo=NEW_YORK)  # a Monday
LAST = date(2026, 12, 31)  # the session before SCAN
EXITS = datetime(2027, 1, 4, 15, 45, tzinfo=NEW_YORK)
ONE_MINUTE = timedelta(minutes=1)
STALE = timedelta(seconds=301)
LEDGER_TABLES = ("cash", "positions", "orders", "fills", "cash_journal", "strategy_state")
UNIVERSE = len(load_universe("sp500"))


# ---- fixtures ----

def sessions_to(last, n):
    """The n trading days ending at `last`, oldest first."""
    days = []
    day = last
    while len(days) < n:
        if CAL.is_trading_day(day):
            days.append(day)
        day -= timedelta(days=1)
    return days[::-1]


def bars(close, last=LAST, n=21):
    """n bars with high 200 and low 100, so %R = last close - 200; earlier closes 150."""
    days = sessions_to(last, n)
    return [Bar(d, D(150), D(200), D(100), D(close) if d == last else D(150), D(1000)) for d in days]


def hlc(rows):
    return [Bar(date(2026, 10, 1) + timedelta(days=i), D(c), D(h), D(lo), D(c), D(1)) for i, (h, lo, c) in
            enumerate(rows)]


class Data:
    """Quotes stamped with the clock's time minus `ages[symbol]`; bars as set; calls counted."""

    def __init__(self, clock):
        self.calendar = MarketCalendar()
        self.clock = clock
        self.prices = {}
        self.ages = {}
        self.bars = {}
        self.failing = set()  # "quotes" and/or "bars"
        self.quote_calls = []
        self.bar_calls = []

    def latest_quotes(self, symbols, asset_class):
        self.quote_calls.append(tuple(symbols))
        if "quotes" in self.failing:
            raise MarketDataError("quotes down")
        return {s: Quote(s, asset_class, D(self.prices[s]), None, None,
                         self.clock() - self.ages.get(s, timedelta(0)), "fake")
                for s in symbols if s in self.prices}

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        self.bar_calls.append((tuple(symbols), asset_class, start, end))
        if "bars" in self.failing:
            raise MarketDataError("bars down")
        return {s: list(self.bars[s]) for s in symbols if s in self.bars}


class Setup:
    def __init__(self, tmp_path, season=FLAT, quality=pass_all, now=SCAN + ONE_MINUTE):
        self.db = make_db(tmp_path, season)
        self.season = season
        self.clock = FakeClock(now)
        self.data = Data(self.clock)
        self.strategy = Oversold(quality)
        self.runner = make_runner(self.db, [self.strategy], self.clock, self.data, season)

    def run(self, schedule, slot_at, late=ONE_MINUTE):
        self.clock.now = slot_at + late
        return self.runner.run_slot(O, schedule, slot_at)

    def candidates(self, last=LAST, **closes):
        """Each symbol gets %R = close - 200 on `last` and a 100.00 quote."""
        for symbol, close in closes.items():
            self.data.bars[symbol] = bars(close, last)
            self.data.prices.setdefault(symbol, "100.00")

    def ledger(self):
        return Ledger(self.db, self.season, MarketCalendar(), self.clock)

    def seed(self, symbol, quantity, price="100.00", at=None):
        """A holding bought at `price` (at `at`, default the clock's time)."""
        if at is not None:
            self.clock.now = at
        self.data.prices.setdefault(symbol, price)
        led = self.ledger()
        try:
            result = led.submit(OrderRequest(O, f"seed:{symbol}:{at}", symbol, "stock", "buy", quantity=quantity),
                                Quote(symbol, "stock", D(price), None, None, self.clock(), "fake"))
            assert result.status == "filled"
        finally:
            led.close()

    def positions(self):
        led = self.ledger()
        try:
            return led.positions(O)
        finally:
            led.close()


def orders(result):
    return [(o["symbol"], o["side"], o["quantity"], o["notional_cents"], o["status"]) for o in result.orders]


def outcomes(result):
    return [(c["rank"], c["symbol"], c["williams_r"], c["outcome"]) for c in result.report["candidates"]]


def holding(result, symbol):
    [row] = [h for h in result.report["holdings"] if h["symbol"] == symbol]
    return row


# ---- indicators: %R by hand ----

# Rows 0-20: HH 110 (row 0), LL 10 (row 1), close 30: %R = (110 - 30) / 100 * -100 = -80.
# Row 21 (rows 1-21): HH 60, LL 10, close 55: (60 - 55) / 50 * -100 = -10.
# Row 22 (rows 2-22): HH 60, LL 30 (row 20), close 50: (60 - 50) / 30 * -100 = -33.333...
HAND = [(110, 50, 55), (60, 10, 55)] + [(60, 50, 55)] * 18 + [(40, 30, 30), (60, 50, 55), (60, 50, 50)]


def test_williams_r_matches_hand_values():
    rows = hlc(HAND)
    wr = williams_r([b.high for b in rows], [b.low for b in rows], [b.close for b in rows])
    assert wr.dtype == "float64" and len(wr) == 23
    assert wr.iloc[:20].isna().all()
    assert abs(wr.iloc[20] - -80) < 1e-9
    assert abs(wr.iloc[21] - -10) < 1e-9
    assert abs(wr.iloc[22] - -100 / 3) < 1e-9


def test_williams_r_is_nan_for_a_flat_window():
    flat = [D(50)] * 21
    wr = williams_r(flat, flat, flat)
    assert wr.isna().all()
    # A flat 21-row window inside a longer series is NaN too.
    rows = hlc([(60, 40, 50)] + [(50, 50, 50)] * 21)
    wr = williams_r([b.high for b in rows], [b.low for b in rows], [b.close for b in rows])
    assert not math.isnan(wr.iloc[20]) and math.isnan(wr.iloc[21])


def test_analyze_rounds_to_four_place_decimals():
    rows = hlc(HAND)
    result = analyze(rows)
    assert isinstance(result, Analysis)
    assert result.williams_r == D("-33.3333") and result.williams_r.as_tuple().exponent == -4
    assert isinstance(result.williams_r_ema, Decimal) and result.williams_r_ema.as_tuple().exponent == -4
    assert (result.close, result.day) == (D(50), rows[-1].day)
    assert analyze(rows[:21]).williams_r == D("-80.0000")
    assert analyze(rows[:22]).williams_r == D("-10.0000")


def test_analyze_rounds_half_even_and_a_close_at_the_high_is_zero():
    # 1/32 and 3/32 are exact in binary: true halves at the fifth place.
    assert indicators._rounded(0.03125) == D("0.0312") and indicators._rounded(-0.09375) == D("-0.0938")
    assert str(analyze(bars(200)).williams_r) == "0.0000"
    assert analyze(bars(100)).williams_r == D("-100.0000")


@pytest.mark.parametrize("bad", [
    {"close": D("NaN")}, {"high": D("Infinity")}, {"low": D(0)}, {"close": D("-1")}, {"close": 150.0},
    {"low": D("sNaN")}, {"high": D(99), "low": D(100)},
])
def test_analyze_bad_data(bad):
    rows = bars(150, n=30)
    rows[5] = dataclasses.replace(rows[5], **bad)
    assert analyze(rows) == "bad_data"


def test_analyze_not_enough_data():
    assert analyze(bars(150, n=20)) == "not_enough_data"
    assert analyze([]) == "not_enough_data"
    assert isinstance(analyze(bars(150, n=21)), Analysis)


def test_analyze_no_range():
    rows = [Bar(d, D(50), D(50), D(50), D(50), D(1)) for d in sessions_to(LAST, 21)]
    assert analyze(rows) == "no_range"
    # Only the last 21 bars count.
    assert analyze([dataclasses.replace(rows[0], high=D(60))] + rows) == "no_range"


# ---- indicators: EMA and trend ----

def test_ema_matches_the_hand_recursion():
    rows = hlc(HAND)
    wr = williams_r([b.high for b in rows], [b.low for b in rows], [b.close for b in rows])
    line = ema(wr)
    assert line.iloc[:20].isna().all()
    a = 2 / 14
    e = wr.iloc[20]  # seeded at the first %R
    expected = [e]
    for x in wr.iloc[21:]:
        e = a * x + (1 - a) * e
        expected.append(e)
    assert all(abs(got - want) < 1e-9 for got, want in zip(line.iloc[20:], expected, strict=True))
    assert line.equals(wr.ewm(span=13, adjust=False).mean())
    assert analyze(rows).williams_r_ema == D(expected[-1]).quantize(D("0.0001"))


def closes_series(closes):
    days = sessions_to(LAST, len(closes))
    return [Bar(d, D(c), D(200), D(100), D(c), D(1)) for d, c in zip(days, closes, strict=True)]


def test_trend_confirmed_for_falling_r_only():
    falling = closes_series([190 - 3 * i for i in range(30)])
    rising = closes_series([105 + 3 * i for i in range(30)])
    assert analyze(falling).trend_confirmed is True
    assert analyze(rising).trend_confirmed is False
    # 22 bars: two EMA values only.
    assert analyze(falling[-22:]).trend_confirmed is False
    assert analyze(falling[-23:]).trend_confirmed is True


def test_only_indicators_imports_pandas():
    # Bracketed spaces keep this file's own text from matching.
    found = subprocess.run(["grep", "-rln", "--include=*.py", "-e", "import[ ]pandas", "-e", "from[ ]pandas", ".",
                            "--exclude-dir=venv"], check=False, cwd=ROOT, capture_output=True, text=True)
    assert found.stdout.splitlines() == ["./strategies/oversold/indicators.py"]
    assert importlib.metadata.version("pandas") == "3.1.1"


# ---- schedules, identity, constants ----

def test_schedules():
    scan, exits, stops = Oversold().schedules
    assert (scan.name, scan.kind, scan.times) == ("scan", "weekly", (time(9, 45),))
    assert (exits.name, exits.kind, exits.times) == ("exits", "market_days", (time(15, 45),))
    assert (stops.name, stops.kind, stops.minutes) == ("stops", "market_interval", 30)

    def on(schedule, day):
        start = datetime.combine(day, time(0), tzinfo=NEW_YORK)
        return [s.astimezone(NEW_YORK).strftime("%H:%M") for s in slots(schedule, CAL, start, start + timedelta(days=1))]

    assert on(exits, date(2027, 11, 26)) == ["12:45"]
    assert on(exits, date(2027, 1, 4)) == ["15:45"]
    week = slots(scan, CAL, datetime(2027, 1, 18, tzinfo=NEW_YORK), datetime(2027, 1, 25, tzinfo=NEW_YORK))
    assert [s.astimezone(NEW_YORK).strftime("%a %Y-%m-%d %H:%M") for s in week] == ["Tue 2027-01-19 09:45"]
    full = on(stops, date(2027, 1, 4))
    assert (len(full), full[0], full[1], full[-1]) == (13, "09:30", "10:00", "15:30")


def test_identity_and_constants():
    s = Oversold()
    assert s.id == O and isinstance(s.quality, BuffettFilter) and len(s.symbols) == UNIVERSE == 503
    assert (oversold.UNIVERSE, oversold.PERIOD, oversold.ENTRY_BELOW, oversold.EXIT_ABOVE, oversold.STOP,
            oversold.MAX_HOLD_DAYS, oversold.MAX_POSITIONS, oversold.POSITION, oversold.SCAN_AT, oversold.EXIT_AT,
            oversold.STOP_MINUTES, oversold.BAR_DAYS) == (
        "sp500", 21, D(-80), D(-20), D("0.10"), 20, 5, D("0.20"), time(9, 45), time(15, 45), 30, 120)
    assert pass_all(["A", "B"], None) == {"A": QualityResult(True, None), "B": QualityResult(True, None)}


def test_unknown_schedule_raises(tmp_path):
    s = Setup(tmp_path)

    class Ctx:
        schedule = "nope"

    with pytest.raises(ValueError, match="unknown schedule"):
        s.strategy.run(Ctx())


def test_strategies_never_read_a_season_file():
    found = subprocess.run(["grep", "-rnE", "--include=*.py", r"load_season|season(-dev)?\.toml", "strategies/"],
                           check=False, cwd=ROOT, capture_output=True, text=True)
    assert found.stdout == ""


# ---- scan: signal and ranking ----

def test_signal_boundary_and_ranking_order(tmp_path):
    s = Setup(tmp_path)
    s.candidates(AAPL="104.5", MSFT="119.9999", NVDA="120", META="115", AMZN="115")
    result = s.run("scan", SCAN)
    assert result.status == "ok"
    assert orders(result) == [(sym, "buy", None, 2000000, "filled") for sym in ("AAPL", "AMZN", "META", "MSFT")]
    assert outcomes(result) == [(1, "AAPL", D("-95.5000"), "buy"), (2, "AMZN", D("-85.0000"), "buy"),
                                (3, "META", D("-85.0000"), "buy"), (4, "MSFT", D("-80.0001"), "buy")]
    assert result.report["counts"] == {"no_data": UNIVERSE - 5, "not_oversold": 1}
    assert [p["symbol"] for p in s.positions()] == ["AAPL", "AMZN", "META", "MSFT"]


def test_scan_report_shape(tmp_path):
    s = Setup(tmp_path, season=SEASON)
    s.candidates(AAPL="104.5")
    result = s.run("scan", SCAN)
    report = result.report
    assert report == {
        "kind": "scan", "run_date": "2027-01-04", "last_session": "2026-12-31", "universe": UNIVERSE,
        "free_slots": 5, "cash": D("100000.00"), "position_size": D("20000.00"),
        "counts": {"no_data": UNIVERSE - 1}, "candidates": [{
            "rank": 1, "symbol": "AAPL", "williams_r": D("-95.5000"),
            "williams_r_ema": report["candidates"][0]["williams_r_ema"],
            "trend_confirmed": report["candidates"][0]["trend_confirmed"], "close": D("104.5"),
            "quality": {"passed": True, "detail": None}, "outcome": "buy"}],
    }
    assert isinstance(report["candidates"][0]["williams_r_ema"], Decimal)
    assert isinstance(report["candidates"][0]["trend_confirmed"], bool)
    # The slippage is the ledger's: 20000 / 100.05 rounds down to 199 shares.
    assert s.positions()[0]["quantity"] == 199


def test_trend_is_not_a_buy_condition(tmp_path):
    s = Setup(tmp_path)
    s.data.bars["AAPL"] = closes_series([D(101) + D("0.1") * i for i in range(30)])  # rising %R
    s.data.bars["MSFT"] = closes_series([190 - 3 * i for i in range(30)])
    s.data.prices.update(AAPL="100.00", MSFT="100.00")
    result = s.run("scan", SCAN)
    trends = {c["symbol"]: c["trend_confirmed"] for c in result.report["candidates"]}
    assert trends == {"MSFT": True, "AAPL": False}
    assert sorted(o[0] for o in orders(result)) == ["AAPL", "MSFT"]


# ---- scan: limits ----

def test_three_held_and_four_candidates_buy_the_top_two(tmp_path):
    s = Setup(tmp_path)
    for symbol in ("JPM", "XOM", "WMT"):
        s.seed(symbol, 10)
    s.candidates(AAPL="101", MSFT="102", NVDA="103", META="104")
    result = s.run("scan", SCAN)
    assert [o[0] for o in orders(result)] == ["AAPL", "MSFT"]
    assert [c["outcome"] for c in result.report["candidates"]] == ["buy", "buy", "no_free_slot", "no_free_slot"]
    assert result.report["free_slots"] == 2
    assert len(s.positions()) == 5
    # Five held: the next scan analyses and reports but orders nothing.
    s.candidates(date(2027, 1, 8), AAPL="101", MSFT="102", NVDA="103", META="104", KO="105")
    result = s.run("scan", SCAN + timedelta(days=7))
    assert result.status == "ok" and result.orders == ()
    assert result.report["free_slots"] == 0
    assert {c["symbol"]: c["outcome"] for c in result.report["candidates"]} == {
        "AAPL": "already_held", "MSFT": "already_held", "NVDA": "no_free_slot", "META": "no_free_slot",
        "KO": "no_free_slot"}
    assert len(s.positions()) == 5


def test_five_held_with_candidates_orders_nothing(tmp_path):
    s = Setup(tmp_path)
    for symbol in ("JPM", "XOM", "WMT", "KO", "PEP"):
        s.seed(symbol, 10)
    s.candidates(AAPL="101", MSFT="102")
    result = s.run("scan", SCAN)
    assert result.orders == ()
    assert [c["outcome"] for c in result.report["candidates"]] == ["no_free_slot", "no_free_slot"]
    assert len(s.positions()) == 5


def test_a_held_candidate_is_not_bought_again_and_uses_no_slot(tmp_path):
    s = Setup(tmp_path)
    for symbol in ("JPM", "XOM", "WMT", "AAPL"):
        s.seed(symbol, 10)
    s.candidates(AAPL="101", MSFT="102", NVDA="103")
    result = s.run("scan", SCAN)
    assert orders(result) == [("MSFT", "buy", None, 2000000, "filled")]
    rows = result.report["candidates"]
    assert [(c["symbol"], c["outcome"]) for c in rows] == [
        ("AAPL", "already_held"), ("MSFT", "buy"), ("NVDA", "no_free_slot")]
    assert rows[0]["quality"] is None and rows[1]["quality"] == {"passed": True, "detail": None}


def test_a_stock_sold_earlier_can_be_bought_again(tmp_path):
    s = Setup(tmp_path)
    s.candidates(AAPL="101")
    assert [o[0] for o in orders(s.run("scan", SCAN))] == ["AAPL"]
    s.data.prices["AAPL"] = "80.00"
    assert orders(s.run("stops", datetime(2027, 1, 5, 10, 0, tzinfo=NEW_YORK)))[0][:2] == ("AAPL", "sell")
    s.data.bars["AAPL"] = bars("101", last=date(2027, 1, 8))
    result = s.run("scan", datetime(2027, 1, 11, 9, 45, tzinfo=NEW_YORK))
    assert orders(result) == [("AAPL", "buy", None, 2000000, "filled")]


# ---- scan: other outcomes ----

def test_cash_below_the_position_size_buys_nothing(tmp_path):
    s = Setup(tmp_path)
    s.seed("JPM", 801)  # $80,100: $19,900 cash left
    s.candidates(AAPL="101")
    result = s.run("scan", SCAN)
    assert result.orders == () and outcomes(result) == [(1, "AAPL", D("-99.0000"), "not_enough_cash")]
    assert result.report["cash"] == D("19900.00")


def test_cash_of_exactly_the_position_size_buys_once(tmp_path):
    s = Setup(tmp_path)
    s.seed("JPM", 800)  # $20,000.00 left
    s.candidates(AAPL="101", MSFT="102")
    result = s.run("scan", SCAN)
    assert orders(result) == [("AAPL", "buy", None, 2000000, "filled")]
    assert [c["outcome"] for c in result.report["candidates"]] == ["buy", "not_enough_cash"]


def test_stale_and_missing_quotes_are_skipped_and_the_next_is_bought(tmp_path):
    s = Setup(tmp_path)
    s.candidates(AAPL="101", MSFT="102", NVDA="103")
    s.data.ages["AAPL"] = STALE
    del s.data.prices["MSFT"]
    result = s.run("scan", SCAN)
    assert orders(result) == [("NVDA", "buy", None, 2000000, "filled")]
    assert [c["outcome"] for c in result.report["candidates"]] == ["no_fresh_quote", "no_fresh_quote", "buy"]


def test_quality_filter_skips_a_failed_symbol(tmp_path):
    calls = []

    def quality(symbols, context):
        calls.append(list(symbols))
        return {sym: QualityResult(sym != "MSFT", {"score": 3 if sym == "MSFT" else 7}) for sym in symbols}

    s = Setup(tmp_path, quality=quality)
    for symbol in ("JPM", "XOM", "WMT", "AAPL"):
        s.seed(symbol, 10)
    s.candidates(AAPL="101", MSFT="102", NVDA="103", META="104")
    result = s.run("scan", SCAN)
    assert calls == [["MSFT", "NVDA", "META"]]
    assert orders(result) == [("NVDA", "buy", None, 2000000, "filled")]
    rows = result.report["candidates"]
    assert [c["outcome"] for c in rows] == ["already_held", "quality_failed", "buy", "no_free_slot"]
    assert rows[1]["quality"] == {"passed": False, "detail": {"score": 3}}
    assert rows[3]["quality"] == {"passed": True, "detail": {"score": 7}}


def test_quality_filter_is_not_called_without_non_held_candidates(tmp_path):
    calls = []
    s = Setup(tmp_path, quality=lambda symbols, context: calls.append(symbols) or {})
    s.seed("AAPL", 10)
    s.candidates(AAPL="101", MSFT="150")
    result = s.run("scan", SCAN)
    assert result.status == "ok" and calls == []
    assert outcomes(result) == [(1, "AAPL", D("-99.0000"), "already_held")]


# ---- the Buffett filter in the scan (S09) ----

def facts(name, cik):
    """CompanyFacts of a fixture reply, as the SEC client extracts it."""
    return sec.extract(cik, sec.reduce(json.loads(fixture(name), parse_float=D)))


NINE = sec.CompanyFacts("0000000009", date(2024, 12, 31), {
    "Cash": D(150), "ShortTermInvestments": D(50), "Liabilities": D(100), "Equity": D(400), "NetIncome": D(100),
    "OperatingCashFlow": D(100), "CapEx": D(10), "CurrentAssets": D(300), "CurrentLiabilities": D(100),
    "OperatingIncome": D(100), "Revenue": D(400), "Assets": D(500), "InterestExpense": D(10)},
    (D(1),) * 7 + (D(-1),) * 3)  # every formula passes but earnings stability (7 of 10)


class FakeClient:
    def __init__(self, found):
        self.found = found
        self.calls = []

    def lookup(self, symbols, now):
        self.calls.append((list(symbols), now))
        return {symbol: self.found[symbol] for symbol in symbols}


class RefusingClient:
    def lookup(self, symbols, now):
        raise AssertionError("exits and stops never look up SEC data")


def test_buffett_filter_skips_low_and_unknown_scores_and_keeps_the_r_order(tmp_path):
    client = FakeClient({"AAPL": facts("four.json", "0002222222"), "MSFT": sec.Unavailable("no_cik"),
                         "NVDA": sec.Unavailable("sec_error", "0000000003"),
                         "META": facts("five.json", "0001111111"), "AMZN": NINE})
    s = Setup(tmp_path, quality=BuffettFilter(client))
    s.candidates(AAPL="101", MSFT="103", NVDA="105", META="110", AMZN="115")  # %R -99, -97, -95, -90, -85
    result = s.run("scan", SCAN)
    assert client.calls == [(["AAPL", "MSFT", "NVDA", "META", "AMZN"], s.clock())]
    assert outcomes(result) == [(1, "AAPL", D("-99.0000"), "quality_failed"),
                                (2, "MSFT", D("-97.0000"), "quality_failed"),
                                (3, "NVDA", D("-95.0000"), "quality_failed"),
                                (4, "META", D("-90.0000"), "buy"), (5, "AMZN", D("-85.0000"), "buy")]
    assert orders(result) == [("META", "buy", None, 2000000, "filled"), ("AMZN", "buy", None, 2000000, "filled")]
    rows = {c["symbol"]: c["quality"] for c in result.report["candidates"]}
    assert [(rows[sym]["passed"], rows[sym]["detail"]["score"], rows[sym]["detail"]["reason"])
            for sym in ("AAPL", "MSFT", "NVDA", "META", "AMZN")] == [
        (False, 4, None), (False, 0, "no_cik"), (False, 0, "sec_error"), (True, 5, None), (True, 9, None)]
    assert rows["NVDA"]["detail"]["cik"] == "0000000003" and rows["META"]["detail"]["cik"] == "0001111111"
    for quality in rows.values():
        assert [f["key"] for f in quality["detail"]["formulas"]] == list(oversold.buffett.KEYS)
    assert rows["META"]["detail"]["formulas"][1] == {"key": "debt_to_equity", "status": "pass",
                                                     "value": D("0.2500")}
    assert result.report == s.runner.run_report(result.run_id)


@pytest.mark.parametrize("user_agent", ["", " \t "])
def test_without_a_user_agent_nothing_is_requested_or_bought(tmp_path, user_agent):
    session = FakeSession()
    client = sec.SecClient(user_agent, tmp_path / "sec" / "cache.db", session=session)
    s = Setup(tmp_path, quality=BuffettFilter(client))
    s.candidates(AAPL="101", MSFT="103")
    result = s.run("scan", SCAN)
    assert session.calls == [] and result.orders == ()
    assert [(c["outcome"], c["quality"]["detail"]["reason"]) for c in result.report["candidates"]] == [
        ("quality_failed", "no_user_agent")] * 2
    assert not (tmp_path / "sec").exists()


def test_exits_and_stops_never_call_the_filter_or_the_sec(tmp_path):
    calls = []
    s = Setup(tmp_path, quality=lambda symbols, context: calls.append(symbols) or {})
    s.seed("AAPL", 10)
    s.data.bars["AAPL"] = bars("190", last=date(2027, 1, 4))
    assert s.run("exits", EXITS + timedelta(days=1)).status == "ok"
    assert s.run("stops", datetime(2027, 1, 5, 10, 0, tzinfo=NEW_YORK)).status == "ok"
    assert calls == []
    s2 = Setup(tmp_path / "b", quality=BuffettFilter(RefusingClient()))
    s2.seed("AAPL", 10)
    s2.data.prices["AAPL"] = "80.00"
    assert s2.run("stops", datetime(2027, 1, 4, 10, 0, tzinfo=NEW_YORK)).status == "ok"
    assert s2.run("exits", EXITS).status == "ok"


class NoRequests:
    def get(self, *args, **kwargs):
        raise AssertionError("constructing the strategy makes no request")


def test_default_filter_reads_the_user_agent_from_config_and_uses_the_repo_cache(monkeypatch):
    monkeypatch.setattr(config, "SEC_USER_AGENT", "Market2027 test@example.com")
    monkeypatch.setattr(sec.requests, "Session", NoRequests)
    cache = ROOT / "data" / "sec_cache.db"
    existed = cache.exists()
    s = Oversold()
    assert isinstance(s.quality, BuffettFilter) and isinstance(s.quality.client, sec.SecClient)
    assert s.quality.client.user_agent == "Market2027 test@example.com"
    assert s.quality.client.cache_path == cache == sec.DEFAULT_CACHE
    assert isinstance(s.quality.client._session, NoRequests)
    build_registry(SEASON)
    assert cache.exists() == existed
    assert Oversold(quality=pass_all).quality is pass_all


def test_scan_skip_reasons_are_counted(tmp_path):
    s = Setup(tmp_path)
    s.candidates(AAPL="101", MSFT="150")
    s.data.bars["NVDA"] = bars("101", last=date(2026, 12, 30))  # no bar for the last session
    s.data.bars["META"] = bars("101", n=20)
    s.data.bars["AMZN"] = [Bar(d, D(50), D(50), D(50), D(50), D(1)) for d in sessions_to(LAST, 21)]
    broken = bars("101")
    broken[3] = dataclasses.replace(broken[3], low=D(0))
    s.data.bars["GOOGL"] = broken
    result = s.run("scan", SCAN)
    assert result.report["counts"] == {"no_data": UNIVERSE - 6, "no_recent_bar": 1, "not_enough_data": 1,
                                       "no_range": 1, "bad_data": 1, "not_oversold": 1}
    assert [o[0] for o in orders(result)] == ["AAPL"]


def test_bars_dated_on_the_run_date_are_ignored(tmp_path):
    s = Setup(tmp_path)
    s.candidates(MSFT="150")
    s.data.bars["MSFT"].append(Bar(date(2027, 1, 4), D(101), D(200), D(100), D(101), D(1)))
    s.data.bars["AAPL"] = bars("101") + [Bar(date(2027, 1, 4), D(190), D(200), D(100), D(190), D(1))]
    s.data.prices["AAPL"] = "100.00"
    result = s.run("scan", SCAN)
    assert outcomes(result) == [(1, "AAPL", D("-99.0000"), "buy")]
    assert result.report["counts"]["not_oversold"] == 1
    # Only a run-date bar left: the last session is missing.
    s.data.bars["AAPL"] = [Bar(date(2027, 1, 11), D(101), D(200), D(100), D(101), D(1))]
    result = s.run("scan", datetime(2027, 1, 11, 9, 45, tzinfo=NEW_YORK))
    assert result.report["counts"]["no_recent_bar"] == 2


# ---- scan: market data calls ----

def test_scan_makes_one_bars_call_and_one_quotes_call(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10)
    s.candidates(AAPL="101", MSFT="102", NVDA="150")
    s.data.quote_calls.clear()
    result = s.runner.run_now(O, "scan")
    assert result.status == "ok"
    assert s.data.bar_calls == [(Oversold().symbols, "stock", date(2026, 9, 6), date(2027, 1, 3))]
    assert s.data.quote_calls == [("MSFT",)]


def test_scan_without_candidates_makes_no_quotes_call(tmp_path):
    s = Setup(tmp_path)
    s.candidates(MSFT="150")
    result = s.run("scan", SCAN)
    assert result.status == "ok" and result.report["candidates"] == [] and s.data.quote_calls == []
    assert len(s.data.bar_calls) == 1


@pytest.mark.parametrize("failing", ["bars", "quotes"])
def test_market_data_errors_make_the_scan_an_error(tmp_path, failing):
    s = Setup(tmp_path)
    s.candidates(AAPL="101")
    s.data.failing.add(failing)
    before = dump(s.db, LEDGER_TABLES)
    result = s.run("scan", SCAN)
    assert result.status == "error" and result.error.startswith("MarketDataError")
    assert result.orders == () and result.report is None
    assert s.runner.latest_report(O, "scan") is None
    assert dump(s.db, LEDGER_TABLES) == before


# ---- exits ----

def test_stop_at_the_exits_run(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10)
    s.data.prices["AAPL"] = "90.01"
    result = s.run("exits", EXITS)
    assert result.orders == ()
    assert holding(result, "AAPL") == {
        "symbol": "AAPL", "quantity": D(10), "average_cost": D(100), "price": D("90.01"), "williams_r": None,
        "skip": "no_data", "trading_days_held": 0, "outcome": "hold", "reason": None}
    s.data.prices["AAPL"] = "90.00"
    result = s.run("exits", EXITS + timedelta(days=1))
    assert orders(result) == [("AAPL", "sell", 10, None, "filled")]
    assert holding(result, "AAPL")["reason"] == "stop" and holding(result, "AAPL")["trading_days_held"] == 1
    assert s.positions() == []


def test_stops_schedule_sells_at_the_same_boundary(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10)
    s.seed("MSFT", 5)
    s.data.prices.update(AAPL="90.01", MSFT="70.00")
    s.data.ages["MSFT"] = STALE
    result = s.run("stops", datetime(2027, 1, 4, 10, 0, tzinfo=NEW_YORK))
    assert result.status == "ok" and result.orders == () and result.report is None
    s.data.prices["AAPL"] = "90.00"
    result = s.run("stops", datetime(2027, 1, 4, 10, 30, tzinfo=NEW_YORK))
    assert orders(result) == [("AAPL", "sell", 10, None, "filled")]
    assert s.data.bar_calls == []
    assert [p["symbol"] for p in s.positions()] == ["MSFT"]


def recovery(s, close, day=date(2027, 1, 4)):
    s.data.bars["AAPL"] = bars(close, last=day)
    return s.run("exits", datetime.combine(day + timedelta(days=1), time(15, 45), tzinfo=NEW_YORK))


def test_recovered_sells_above_minus_20_only(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10)
    result = recovery(s, "180")
    assert result.orders == () and holding(result, "AAPL")["williams_r"] == D("-20.0000")
    result = recovery(s, "180.0001", date(2027, 1, 5))
    assert orders(result) == [("AAPL", "sell", 10, None, "filled")]
    assert holding(result, "AAPL")["williams_r"] == D("-19.9999") and holding(result, "AAPL")["reason"] == "recovered"


def test_recovered_sells_with_a_stale_quote_and_the_refusal_is_recorded(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10)
    s.data.ages["AAPL"] = STALE
    result = recovery(s, "190")
    assert [(o["symbol"], o["side"], o["quantity"], o["status"], o["reject_reason"]) for o in result.orders] == [
        ("AAPL", "sell", D(10), "rejected", "stale_quote")]
    assert holding(result, "AAPL")["price"] is None and holding(result, "AAPL")["outcome"] == "sell"
    del s.data.prices["AAPL"]
    result = recovery(s, "190", date(2027, 1, 5))
    assert [(o["status"], o["reject_reason"]) for o in result.orders] == [("rejected", "missing_quote")]
    s.data.prices["AAPL"] = "100.00"
    s.data.ages.clear()
    result = recovery(s, "190", date(2027, 1, 6))
    assert orders(result) == [("AAPL", "sell", 10, None, "filled")]


def test_a_skipped_analysis_is_not_recovered(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10)
    s.data.bars["AAPL"] = bars("190", last=date(2027, 1, 4), n=20)
    result = s.run("exits", datetime(2027, 1, 5, 15, 45, tzinfo=NEW_YORK))
    assert result.orders == ()
    assert holding(result, "AAPL")["skip"] == "not_enough_data" and holding(result, "AAPL")["williams_r"] is None


def test_time_exit_counts_trading_days_and_skips_the_holiday(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10, at=datetime(2027, 1, 4, 9, 46, tzinfo=NEW_YORK))  # Monday
    # 2027-01-18 is a holiday: 2027-02-01 is the 19th trading day after, 2027-02-02 the 20th.
    result = s.run("exits", datetime(2027, 2, 1, 15, 45, tzinfo=NEW_YORK))
    assert result.orders == () and holding(result, "AAPL")["trading_days_held"] == 19
    result = s.run("exits", datetime(2027, 2, 2, 15, 45, tzinfo=NEW_YORK))
    assert orders(result) == [("AAPL", "sell", 10, None, "filled")]
    assert holding(result, "AAPL")["trading_days_held"] == 20 and holding(result, "AAPL")["reason"] == "time"


def test_entry_date_is_the_latest_buy_fill(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10, at=datetime(2027, 1, 4, 9, 46, tzinfo=NEW_YORK))
    s.seed("MSFT", 10, at=datetime(2027, 1, 5, 9, 46, tzinfo=NEW_YORK))
    # Bought 15:59 New York on 01-05 is 20:59 UTC: still 01-05 in New York.
    s.seed("NVDA", 10, at=datetime(2027, 1, 5, 15, 59, tzinfo=NEW_YORK))
    result = s.run("exits", datetime(2027, 2, 2, 15, 45, tzinfo=NEW_YORK))
    assert [(h["symbol"], h["trading_days_held"], h["outcome"]) for h in result.report["holdings"]] == [
        ("AAPL", 20, "sell"), ("MSFT", 19, "hold"), ("NVDA", 19, "hold")]


def test_several_exits_report_the_first_reason(tmp_path):
    s = Setup(tmp_path)
    for symbol in ("AAPL", "MSFT", "NVDA"):
        s.seed(symbol, 10, at=datetime(2027, 1, 4, 9, 46, tzinfo=NEW_YORK))
    day = date(2027, 2, 1)  # the exits run on 02-02 is the 20th trading day
    s.data.bars.update(AAPL=bars("190", last=day), MSFT=bars("190", last=day), NVDA=bars("150", last=day))
    s.data.prices.update(AAPL="90.00", MSFT="95.00", NVDA="95.00")
    result = s.run("exits", datetime(2027, 2, 2, 15, 45, tzinfo=NEW_YORK))
    assert orders(result) == [(sym, "sell", 10, None, "filled") for sym in ("AAPL", "MSFT", "NVDA")]
    assert [h["reason"] for h in result.report["holdings"]] == ["stop", "recovered", "time"]


def test_exits_report_and_calls_with_no_holding(tmp_path):
    s = Setup(tmp_path)
    result = s.run("exits", EXITS)
    assert result.status == "ok" and result.orders == ()
    assert result.report == {"kind": "exits", "run_date": "2027-01-04", "last_session": "2026-12-31",
                             "holdings": []}
    assert s.run("stops", datetime(2027, 1, 4, 10, 0, tzinfo=NEW_YORK)).orders == ()
    assert s.data.bar_calls == [] and s.data.quote_calls == []


def test_exits_make_one_bars_call_and_one_quotes_call(tmp_path):
    s = Setup(tmp_path)
    s.seed("MSFT", 10)
    s.seed("AAPL", 10)
    s.runner.run_now(O, "exits")
    assert s.data.bar_calls == [(("AAPL", "MSFT"), "stock", date(2026, 9, 6), date(2027, 1, 3))]
    assert s.data.quote_calls == [("AAPL", "MSFT")]


@pytest.mark.parametrize("schedule, slot_at", [("exits", EXITS), ("stops", datetime(2027, 1, 4, 10, 0,
                                                                                   tzinfo=NEW_YORK))])
def test_market_data_errors_make_exits_and_stops_errors(tmp_path, schedule, slot_at):
    s = Setup(tmp_path)
    s.seed("AAPL", 10)
    s.data.prices["AAPL"] = "50.00"
    s.data.failing.add("quotes")
    result = s.run(schedule, slot_at)
    assert result.status == "error" and result.orders == () and result.report is None
    assert len(s.positions()) == 1


def test_a_split_does_not_trigger_the_stop(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10)
    led = s.ledger()
    try:
        led.apply_split("AAPL", 2, 1)
    finally:
        led.close()
    [position] = s.positions()
    assert (position["quantity"], position["average_cost"]) == (D(20), D(50))
    s.data.prices["AAPL"] = "50.00"  # half the fill price
    assert s.run("stops", datetime(2027, 1, 4, 10, 0, tzinfo=NEW_YORK)).orders == ()
    assert s.run("exits", EXITS).orders == ()
    s.data.prices["AAPL"] = "45.00"
    assert orders(s.run("stops", datetime(2027, 1, 5, 10, 0, tzinfo=NEW_YORK))) == [
        ("AAPL", "sell", 20, None, "filled")]


def test_other_asset_classes_are_ignored(tmp_path):
    s = Setup(tmp_path)
    led = s.ledger()
    try:
        led.submit(OrderRequest(O, "seed:btc", "BTC/USD", "crypto", "buy", quantity=D("0.1")),
                   Quote("BTC/USD", "crypto", D("50000"), None, None, s.clock(), "fake"))
    finally:
        led.close()
    assert s.run("exits", EXITS).report["holdings"] == []
    assert s.data.quote_calls == [] and s.data.bar_calls == []


# ---- reports, dry runs, state ----

def test_scan_report_is_stored_and_the_latest_real_one_is_read(tmp_path):
    s = Setup(tmp_path)
    s.candidates(AAPL="104.5", MSFT="150")
    first = s.run("scan", SCAN)
    s.candidates(date(2027, 1, 8), AAPL="104.5", MSFT="150")
    second = s.run("scan", SCAN + timedelta(days=7))
    assert first.report == s.runner.run_report(first.run_id)
    assert first.report["candidates"][0]["williams_r"].as_tuple() == D("-95.5000").as_tuple()
    dry = s.runner.run_now(O, "scan")
    assert dry.report is not None and dry.run_id > second.run_id
    run, report = s.runner.latest_report(O, "scan")
    assert run["id"] == second.run_id and report == second.report == s.runner.run_report(second.run_id)
    assert report["candidates"][0]["outcome"] == "already_held"


def test_dry_run_scan_changes_nothing(tmp_path):
    s = Setup(tmp_path)
    s.candidates(AAPL="104.5", MSFT="101")
    before = dump(s.db, LEDGER_TABLES)
    result = s.runner.run_now(O, "scan")
    assert result.status == "ok"
    assert orders(result) == [("MSFT", "buy", None, 2000000, "dry_run"), ("AAPL", "buy", None, 2000000, "dry_run")]
    assert result.report["kind"] == "scan" and result.report == s.runner.run_report(result.run_id)
    assert dump(s.db, LEDGER_TABLES) == before
    assert s.runner.latest_report(O, "scan") is None


def test_dry_runs_of_exits_and_stops_change_nothing(tmp_path):
    s = Setup(tmp_path)
    s.seed("AAPL", 10)
    s.data.prices["AAPL"] = "80.00"
    before = dump(s.db, LEDGER_TABLES)
    for schedule in ("exits", "stops"):
        result = s.runner.run_now(O, schedule)
        assert result.status == "ok" and orders(result) == [("AAPL", "sell", 10, None, "dry_run")]
    assert dump(s.db, LEDGER_TABLES) == before


def test_no_state_is_written(tmp_path):
    s = Setup(tmp_path)
    s.candidates(AAPL="104.5")
    s.run("scan", SCAN)
    s.run("exits", EXITS)
    s.run("stops", datetime(2027, 1, 5, 10, 0, tzinfo=NEW_YORK))
    assert dump(s.db, ("strategy_state",)) == {"strategy_state": []}


def test_manual_run_dates_come_from_the_clock(tmp_path):
    s = Setup(tmp_path, now=datetime(2027, 1, 19, 0, 30, tzinfo=NEW_YORK))  # Tuesday, after the holiday
    result = s.runner.run_now(O, "exits")
    assert (result.report["run_date"], result.report["last_session"]) == ("2027-01-19", "2027-01-15")
