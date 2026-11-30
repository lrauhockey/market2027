import dataclasses
import json
import sqlite3
import subprocess
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from types import SimpleNamespace

import pytest
import requests

from engine.ledger import Ledger
from engine.schedule import slots
from llm.client import LLMClient
from llm.errors import LLMTimeoutError
from llm.models import load_models
from marketdata.base import Bar, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar
from marketdata.universe import load_universe
from strategies import ai_stocks
from strategies.ai_stocks import AIStocks
from strategies.ai_stocks.technical import analyze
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

C = "ai-claude-stocks"
O = "ai-openai-stocks"
N = "ai-nemotron-stocks"
SLOTS = {C: "claude", O: "openai", N: "nemotron"}
PRICES = {"AAMI": "50.00", "AAOI": "20.00", "AAT": "25.00", "ABCB": "60.00", "ABG": "200.00", "ABM": "10.00"}
DAY1 = datetime(2027, 1, 5, 9, 45, tzinfo=NEW_YORK)  # a Tuesday
DAY2 = datetime(2027, 1, 6, 9, 45, tzinfo=NEW_YORK)
ONE_MINUTE = timedelta(minutes=1)
LEDGER_TABLES = ("cash", "positions", "orders", "fills", "cash_journal", "strategy_state")
SLIP = Decimal("0.0005")  # 5 bps, config/season.toml
UNIVERSE = load_universe("small_mid")


class FakeLLM:
    """Answers complete_json with the next reply (a dict, or an exception to raise)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def complete_json(self, slot, system, prompt, validate, competitor_id, run_id=None):
        self.calls.append(SimpleNamespace(slot=slot, system=system, prompt=prompt,
                                          competitor_id=competitor_id, run_id=run_id))
        reply = self.replies.pop(0) if self.replies else {"trades": []}
        if isinstance(reply, BaseException):
            raise reply
        validate(reply)
        return SimpleNamespace(data=reply)


class Market(FreshQuotes):
    """Quotes stamped with the clock's time minus `ages[symbol]`; bars returned unfiltered; calls counted."""

    def __init__(self, clock, prices=PRICES):
        super().__init__(clock, prices)
        self.ages = {}
        self.bad = {}  # symbol -> function replacing its quote, or None to drop it
        self.quote_calls = []
        self.bar_calls = []

    def latest_quotes(self, symbols, asset_class):
        self.quote_calls.append((tuple(symbols), asset_class))
        quotes = {s: Quote(s, asset_class, Decimal(self.prices[s]), None, None,
                           self.clock() - self.ages.get(s, timedelta(0)), "fake")
                  for s in symbols if s in self.prices}
        for symbol, change in self.bad.items():
            if symbol in quotes:
                if change is None:
                    del quotes[symbol]
                else:
                    quotes[symbol] = change(quotes[symbol])
        return quotes

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        self.bar_calls.append((tuple(symbols), asset_class, start, end))
        return {s: list(self._bars[s]) for s in symbols if s in self._bars}


def buy(symbol, usd, **extra):
    return {"symbol": symbol, "action": "buy", "usd": usd, **extra}


def sell(symbol, quantity):
    return {"symbol": symbol, "action": "sell", "quantity": quantity}


def setup(tmp_path, llm=None, ids=(C,), now=DAY1 + ONE_MINUTE, season=SEASON):
    db = make_db(tmp_path, season)
    clock = FakeClock(now)
    data = Market(clock)
    runner = make_runner(db, [AIStocks(i, SLOTS[i]) for i in ids], clock, data, season,
                         None if llm is None else (lambda: llm))
    return db, runner, clock


def run_at(runner, clock, competitor, schedule, at, late=ONE_MINUTE):
    clock.now = at + late
    return runner.run_slot(competitor, schedule, at)


def account(db, competitor=C, season=SEASON):
    led = Ledger(db, season, MarketCalendar(), lambda: DAY1)
    try:
        return led.cash(competitor), led.positions(competitor), led.fills(competitor)
    finally:
        led.close()


def rejections(runner, run_id):
    return [(r["seq"], r["reason"], json.loads(r["item"])) for r in runner.run_rejections(run_id)]


def reasons(result):
    return [(r["seq"], r["reason"]) for r in result.rejections]


def closes_bars(day, closes):
    """Bars with these closes, the last one dated the day before `day`."""
    return [Bar(day - timedelta(days=len(closes) - i), c, c, c, c, Decimal(1000)) for i, c in enumerate(closes)]


RISING = [Decimal(100 + i) for i in range(60)]


# ---- schedules ----

def test_schedules():
    decide, stops = AIStocks(C, "claude").schedules
    calendar = MarketCalendar()

    def on(schedule, day):
        start = datetime.combine(day, datetime.min.time(), tzinfo=NEW_YORK)
        return [s.astimezone(NEW_YORK).strftime("%H:%M") for s in slots(schedule, calendar, start,
                                                                        start + timedelta(days=1))]

    assert slots(decide, calendar, SEASON.start, SEASON.end)[0] == datetime(2027, 1, 4, 9, 45, tzinfo=NEW_YORK)
    for day in (date(2027, 1, 9), date(2027, 1, 10), date(2027, 1, 18)):
        assert on(decide, day) == [] and on(stops, day) == []
    assert on(decide, date(2027, 11, 26)) == ["09:45"]
    assert on(decide, date(2027, 1, 5)) == ["09:45"]
    assert on(stops, date(2027, 1, 5)) == [f"{9 + (30 + 30 * i) // 60:02d}:{(30 + 30 * i) % 60:02d}"
                                           for i in range(13)]
    assert on(stops, date(2027, 1, 5))[-1] == "15:30"
    assert on(stops, date(2027, 11, 26)) == ["09:30", "10:00", "10:30", "11:00", "11:30", "12:00", "12:30"]


# ---- identical prompts ----

def forbidden_words():
    models = load_models(ROOT / "config" / "models.toml")
    words = [C, O, N, "ai-", *models.slots]
    for slot in models.slots.values():
        words += [slot.primary.model, slot.primary.provider]
    return words


def test_three_competitors_send_identical_prompts(tmp_path):
    llm = FakeLLM(*[{"trades": [buy("AAMI", "10000.00"), sell("AAOI", "1")]}] * 3)
    _db, runner, clock = setup(tmp_path, llm, ids=(C, O, N))
    runner.market_data.set_bars("AAMI", closes_bars(DAY2.date(), RISING))
    for competitor in (C, O, N):
        run_at(runner, clock, competitor, "decide", DAY1)
    for competitor in (C, O, N):
        run_at(runner, clock, competitor, "decide", DAY2)
    calls = llm.calls
    assert [c.slot for c in calls] == ["claude", "openai", "nemotron"] * 2
    assert [c.competitor_id for c in calls] == [C, O, N] * 2
    for group in (calls[0:3], calls[3:6]):
        assert len({c.prompt for c in group}) == 1
        assert len({c.system for c in group}) == 1
    assert calls[0].prompt != calls[3].prompt
    assert "- AAMI: 199 shares, " in calls[3].prompt and "technical analysis: SELL" in calls[3].prompt
    for call in calls:
        text = (call.system + call.prompt).lower()
        for word in forbidden_words():
            assert word.lower() not in text, word


def test_different_cash_gives_a_different_prompt(tmp_path):
    llm = FakeLLM({"trades": [buy("AAMI", "1000.00")]}, {"trades": []})
    _db, runner, clock = setup(tmp_path, llm, ids=(C, O))
    run_at(runner, clock, C, "decide", DAY1)
    run_at(runner, clock, O, "decide", DAY1)
    run_at(runner, clock, C, "decide", DAY2)
    run_at(runner, clock, O, "decide", DAY2)
    assert llm.calls[0].prompt == llm.calls[1].prompt
    assert llm.calls[2].prompt != llm.calls[3].prompt
    assert "Cash: $100,000.00\n" in llm.calls[3].prompt
    assert "Cash: $100,000.00\n" not in llm.calls[2].prompt


def test_prompt_is_byte_identical_for_identical_inputs():
    at = DAY1
    quotes = {s: Quote(s, "stock", Decimal(p), None, None, at, "fake") for s, p in PRICES.items()}
    positions = [{"symbol": "AAT", "asset_class": "stock", "quantity": Decimal(10),
                  "cost_basis": Decimal("250.00"), "average_cost": Decimal(25)}]
    args = (at, Decimal("100000.00"), Decimal("99750.00"), positions, quotes, list(PRICES),
            {"AAT": RISING}, 5, 300)
    assert AIStocks(C, "claude").prompt(*args) == AIStocks(N, "nemotron").prompt(*args)
    with pytest.raises(TypeError, match="float"):
        AIStocks(C, "claude").prompt(*args[:-1], 300.0)


# ---- validation in real runs ----

def test_out_of_universe_symbols_are_rejected_and_a_valid_buy_fills(tmp_path):
    assert "AAPL" not in UNIVERSE and "AAMI" in UNIVERSE
    trades = [buy("AAPL", "100.00"), buy(7, "100.00"), {"action": "buy", "usd": "100.00"}, buy("AAMI", "1000.00")]
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": trades}))
    runner.market_data.prices["AAPL"] = "200.00"  # a quote does not make it tradable
    result = run_at(runner, clock, C, "decide", DAY1)
    assert result.status == "ok"
    assert rejections(runner, result.run_id) == [(0, "unknown_symbol", trades[0]), (1, "unknown_symbol", trades[1]),
                                                 (2, "unknown_symbol", trades[2])]
    assert [(o["symbol"], o["status"]) for o in result.orders] == [("AAMI", "filled")]
    _, [position], _ = account(db)
    assert (position["symbol"], position["quantity"]) == ("AAMI", 19)


def test_position_limit(tmp_path):
    trades = [buy("AAMI", "20000.01"), buy("AAOI", "20000.00"), buy("ABCB", "15000.00"), buy("ABCB", "5000.01")]
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": trades}))
    result = run_at(runner, clock, C, "decide", DAY1)
    assert rejections(runner, result.run_id) == [(0, "position_limit", trades[0]), (3, "position_limit", trades[3])]
    assert [(o["symbol"], o["status"]) for o in result.orders] == [("AAOI", "filled"), ("ABCB", "filled")]

    # An existing holding counts toward the limit.
    cash, positions, _ = account(db)
    aaoi = next(p for p in positions if p["symbol"] == "AAOI")["quantity"]
    value = cash + sum(p["quantity"] * Decimal(PRICES[p["symbol"]]) for p in positions)
    room = (value * Decimal("0.20") - aaoi * Decimal("20.00")).quantize(Decimal("0.01"), ROUND_DOWN)
    runner.llm = lambda: FakeLLM({"trades": [buy("AAOI", str(room + Decimal("0.01")))]})
    assert reasons(run_at(runner, clock, C, "decide", DAY2)) == [(0, "position_limit")]


def test_buy_to_exactly_the_limit_with_a_holding_is_accepted(tmp_path):
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": [buy("AAOI", "10000.00")]}))
    run_at(runner, clock, C, "decide", DAY1)
    runner.market_data.prices["AAOI"] = "20.01"  # makes the room below whole cents
    cash, [p], _ = account(db)
    price = Decimal("20.01")
    room = Decimal("0.20") * (cash + p["quantity"] * price) - p["quantity"] * price
    assert room == Decimal("10015.01")
    runner.llm = lambda: FakeLLM({"trades": [buy("AAOI", str(room))]})
    result = run_at(runner, clock, C, "decide", DAY2)
    assert result.rejections == () and [o["status"] for o in result.orders] == ["filled"]


@pytest.mark.parametrize(("last", "rejected"), [("18000.00", []), ("18000.01", [(4, "cash_floor")])])
def test_cash_floor(tmp_path, last, rejected):
    trades = [buy("AAMI", "20000.00"), buy("AAOI", "20000.00"), buy("AAT", "20000.00"), buy("ABCB", "20000.00"),
              buy("ABG", last)]
    _db, runner, clock = setup(tmp_path, FakeLLM({"trades": trades}))
    result = run_at(runner, clock, C, "decide", DAY1)
    assert reasons(result) == rejected
    assert len(result.orders) == 5 - len(rejected)
    assert {o["status"] for o in result.orders} == {"filled"}


# ---- model prices ignored, stops ----

def test_model_price_limit_and_stop_are_ignored(tmp_path):
    trades = [buy("AAMI", "1000.00", price="1.00"), buy("AAOI", "1000.00", limit="1.00", stop="1.00")]
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": trades}))
    run_at(runner, clock, C, "decide", DAY1)
    _, positions, fills = account(db)
    assert [(f["symbol"], f["price"]) for f in fills] == [
        ("AAMI", Decimal("50.00") * (1 + SLIP)), ("AAOI", Decimal("20.00") * (1 + SLIP))]
    aaoi = next(p for p in positions if p["symbol"] == "AAOI")
    stop = aaoi["average_cost"] * Decimal("0.85")
    runner.market_data.prices["AAOI"] = str(stop.quantize(Decimal("0.01"), ROUND_UP))
    assert run_at(runner, clock, C, "stops", DAY1.replace(hour=10, minute=0)).orders == ()
    runner.market_data.prices["AAOI"] = str(stop.quantize(Decimal("0.01"), ROUND_DOWN))  # far above the model's 1.00
    [order] = run_at(runner, clock, C, "stops", DAY1.replace(hour=10, minute=30)).orders
    assert (order["symbol"], order["side"], order["status"]) == ("AAOI", "sell", "filled")


def bought(tmp_path, symbol="AAMI"):
    llm = FakeLLM({"trades": [buy(symbol, "10000.00")]})
    db, runner, clock = setup(tmp_path, llm)
    run_at(runner, clock, C, "decide", DAY1)
    _, [position], _ = account(db)
    return db, runner, clock, llm, position


def test_triggered_stop_sells_everything_without_a_model_call(tmp_path):
    db, runner, clock, llm, position = bought(tmp_path)
    below = (position["average_cost"] * Decimal("0.85")).quantize(Decimal("0.01"), ROUND_DOWN)
    runner.market_data.prices["AAMI"] = str(below)
    result = run_at(runner, clock, C, "stops", DAY1.replace(hour=10, minute=0))
    assert result.status == "ok"
    [order] = result.orders
    assert (order["side"], order["quantity"], order["status"]) == ("sell", position["quantity"], "filled")
    _, positions, fills = account(db)
    assert positions == []
    assert fills[-1]["side"] == "sell" and fills[-1]["price"] == below * (1 - SLIP)
    assert len(llm.calls) == 1  # only the decision that bought


def test_stop_at_exactly_the_stop_sells_and_a_cent_above_does_not(tmp_path):
    _db, runner, clock, _llm, position = bought(tmp_path)
    strategy = runner.registry.strategy(C)
    exact = position["average_cost"] * (1 - ai_stocks.STOP)
    holder = {"quote": Quote("AAMI", "stock", exact, None, None, clock(), "fake")}
    context = SimpleNamespace(
        account=SimpleNamespace(positions=lambda: [position]),
        market_data=SimpleNamespace(latest_quotes=lambda symbols, asset_class: {"AAMI": holder["quote"]}))
    assert strategy.stops(context) == [ai_stocks.Order("AAMI", "stock", "sell", quantity=position["quantity"])]
    holder["quote"] = dataclasses.replace(holder["quote"], price=exact + Decimal("0.01"))
    assert strategy.stops(context) == []


BAD_QUOTES = {
    "no quote": None,
    "price 0": lambda q: dataclasses.replace(q, price=Decimal(0)),
    "wrong symbol": lambda q: dataclasses.replace(q, symbol="AAOI"),
    "crypto": lambda q: dataclasses.replace(q, asset_class="crypto"),
}


@pytest.mark.parametrize("kind", list(BAD_QUOTES))
def test_stop_skips_a_holding_without_a_usable_quote(tmp_path, kind):
    db, runner, clock, _llm, position = bought(tmp_path)
    runner.market_data.prices["AAMI"] = "1.00"
    runner.market_data.bad["AAMI"] = BAD_QUOTES[kind]
    result = run_at(runner, clock, C, "stops", DAY1.replace(hour=10, minute=0))
    assert result.status == "ok" and result.orders == ()
    assert account(db)[1] == [position]


def test_stale_stop_quote_is_recorded_and_the_holding_stays(tmp_path):
    db, runner, clock, _llm, position = bought(tmp_path)
    runner.market_data.prices["AAMI"] = "1.00"
    runner.market_data.ages["AAMI"] = timedelta(seconds=301)
    [order] = run_at(runner, clock, C, "stops", DAY1.replace(hour=10, minute=0)).orders
    assert (order["side"], order["status"], order["reject_reason"]) == ("sell", "rejected", "stale_quote")
    assert account(db)[1] == [position]
    runner.market_data.ages = {}
    [order] = run_at(runner, clock, C, "stops", DAY1.replace(hour=10, minute=30)).orders
    assert order["status"] == "filled"


def test_stop_ignores_a_crypto_row_of_the_same_symbol(tmp_path):
    _db, runner, clock = setup(tmp_path, FakeLLM())
    conn = sqlite3.connect(_db)
    conn.execute("INSERT INTO positions VALUES (?, 'AAMI', 'crypto', '2', 10000)", (C,))
    conn.commit()
    conn.close()
    runner.market_data.prices["AAMI"] = "1.00"
    result = run_at(runner, clock, C, "stops", DAY1.replace(hour=10, minute=0))
    assert result.status == "ok" and result.orders == ()
    assert runner.market_data.quote_calls == []


def test_no_stock_holding_means_no_market_data_call(tmp_path):
    _db, runner, clock = setup(tmp_path, FakeLLM())
    assert run_at(runner, clock, C, "stops", DAY1.replace(hour=10, minute=0)).status == "ok"
    assert runner.market_data.quote_calls == [] and runner.market_data.bar_calls == []


# ---- sells before buys, whole shares ----

def test_sell_before_buy_and_proceeds_pay_for_the_buy(tmp_path):
    first = [buy(s, "19000.00") for s in ("AAMI", "AAOI", "AAT", "ABCB", "ABG")]
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": first}))
    assert run_at(runner, clock, C, "decide", DAY1).status == "ok"
    cash, positions, _ = account(db)
    assert cash < Decimal("10000.00")
    aami = next(p for p in positions if p["symbol"] == "AAMI")["quantity"]
    runner.llm = lambda: FakeLLM({"trades": [buy("ABM", "10000.00"), sell("AAMI", str(aami))]})
    result = run_at(runner, clock, C, "decide", DAY2)
    assert result.rejections == ()
    assert [(o["seq"], o["side"], o["symbol"], o["status"]) for o in result.orders] == [
        (0, "sell", "AAMI", "filled"), (1, "buy", "ABM", "filled")]
    _, positions, _ = account(db)
    assert [p["symbol"] for p in positions] == ["AAOI", "AAT", "ABCB", "ABG", "ABM"]


def test_fractional_sells_round_down_to_whole_shares(tmp_path):
    db, runner, clock, _llm, position = bought(tmp_path, "AAOI")
    runner.llm = lambda: FakeLLM({"trades": [sell("AAOI", "2.7"), sell("AAOI", "0.5")]})
    result = run_at(runner, clock, C, "decide", DAY2)
    assert reasons(result) == [(1, "invalid_amount")]
    [order] = result.orders
    assert (order["side"], order["quantity"], order["status"]) == ("sell", 2, "filled")
    assert account(db)[1][0]["quantity"] == position["quantity"] - 2


# ---- buyable symbols and the season's values ----

def test_buyable_symbols_need_a_fresh_quote(tmp_path):
    db, runner, clock, _llm, aat = bought(tmp_path, "AAT")
    data = runner.market_data
    data.ages = {"AAOI": timedelta(seconds=300), "ABCB": timedelta(seconds=301), "AAT": timedelta(seconds=900)}
    llm = FakeLLM({"trades": [buy("AAOI", "1000.00"), buy("ABCB", "1000.00")]})
    runner.llm = lambda: llm
    cash, _, _ = account(db)
    result = run_at(runner, clock, C, "decide", DAY2, late=timedelta(0))  # the clock at 09:45
    assert reasons(result) == [(1, "missing_quote")]
    assert [(o["symbol"], o["status"]) for o in result.orders] == [("AAOI", "filled")]
    prompt = llm.calls[0].prompt
    prices = prompt.split("## Current prices")[1].split("## Rules")[0]
    assert "- AAOI: $20.00\n" in prices and "- ABCB" not in prices and "- AAT" not in prices
    assert f"\n{len(UNIVERSE) - 4} of the {len(UNIVERSE)} listed symbols have no recent price" in prices
    assert f"- AAT: {aat['quantity']} shares, " in prompt and "price $25.00, " in prompt
    assert f"Portfolio value: ${cash + aat['quantity'] * Decimal('25.00'):,} " in prompt


def test_the_given_seasons_stale_limit_and_slippage_are_used(tmp_path):
    season = dataclasses.replace(SEASON, stale_quote_seconds={"stock": 600, "crypto": 300},
                                 slippage_bps={"stock": 50, "crypto": 25})
    llm = FakeLLM({"trades": [buy("AAOI", "1000.00"), buy("ABCB", "1000.00")]})
    db, runner, clock = setup(tmp_path, llm, season=season)
    runner.market_data.ages = {"AAOI": timedelta(seconds=500), "ABCB": timedelta(seconds=601)}
    result = run_at(runner, clock, C, "decide", DAY1, late=timedelta(0))
    assert reasons(result) == [(1, "missing_quote")]
    prompt = llm.calls[0].prompt
    assert "- AAOI: $20.00\n" in prompt and "- ABCB" not in prompt
    assert "at most 600 seconds old" in prompt and "50 bps (0.5%)" in prompt
    assert "300 seconds" not in prompt and "5 bps" not in prompt
    _, _, [fill] = account(db, season=season)
    assert fill["price"] == Decimal("20.00") * Decimal("1.005")


def test_strategies_never_read_a_season_file():
    found = subprocess.run(["grep", "-rnE", "--include=*.py", r"load_season|season(-dev)?\.toml", "strategies/"],
                           check=False, cwd=ROOT, capture_output=True, text=True)
    assert found.stdout == ""


# ---- technical analysis ----

def test_technical_analysis():
    assert analyze(RISING[:49]) is None
    rising = analyze(RISING[:50])
    assert (rising.signal, rising.rank) == ("SELL", 1) and "percentile rank above 0.9" in rising.reason
    falling = analyze(list(reversed(RISING[:50])))
    assert falling.signal == "SELL" and falling.reason == "SMA20 below SMA50" and falling.rank == Decimal(1) / 21
    hold = analyze([Decimal(10)] * 30 + [Decimal(20)] * 19 + [Decimal(19)])
    assert hold.sma20 == Decimal("19.95") and hold.sma50 > 0 and hold.sma20 > hold.sma50
    assert (hold.signal, hold.rank) == ("HOLD", Decimal(2) / 21)
    flat = analyze([Decimal("7.5")] * 50)
    assert (flat.signal, flat.sma20, flat.sma50, flat.rank) == ("NEUTRAL", Decimal("7.5"), Decimal("7.5"),
                                                                 Decimal(11) / 21)
    # SMA20 > SMA50 but the rank (17/21) is neither below 0.75 nor above 0.9.
    high = analyze([Decimal(10)] * 29 + [Decimal(20)] * 4 + [Decimal(18)] * 16 + [Decimal(19)])
    assert (high.signal, high.rank, high.sma20, high.sma50) == ("NEUTRAL", Decimal(17) / 21, Decimal("18.35"),
                                                                 Decimal("13.54"))
    closes = [Decimal("1.01") + Decimal("0.01") * i for i in range(50)]
    exact = analyze(closes)
    assert exact.sma20 == sum(closes[-20:]) / 20 == Decimal("1.405")
    assert exact.sma50 == Decimal("1.255")
    with pytest.raises(TypeError):
        analyze([1.5] * 50)


def test_bars_are_for_held_symbols_and_end_the_day_before(tmp_path):
    _db, runner, clock, _llm, _aami = bought(tmp_path)
    data = runner.market_data
    assert data.bar_calls == []  # nothing held on day 1
    closes = [Decimal(100 - i) for i in range(55)]  # falling: SELL by SMA20 < SMA50
    data.set_bars("AAMI", [*closes_bars(DAY2.date(), closes),
                           Bar(DAY2.date(), Decimal(10**6), Decimal(10**6), Decimal(10**6), Decimal(10**6), Decimal(1))])
    data.set_bars("AAOI", closes_bars(DAY2.date(), RISING))
    llm = FakeLLM()
    runner.llm = lambda: llm
    run_at(runner, clock, C, "decide", DAY2)
    end = date(2027, 1, 5)
    assert data.bar_calls == [(("AAMI",), "stock", end - timedelta(days=120), end)]
    expected = analyze(closes)
    assert (f"technical analysis: SELL (SMA20 below SMA50); SMA20 ${expected.sma20.quantize(Decimal('0.01'))},"
            f" SMA50 ${expected.sma50.quantize(Decimal('0.01'))}, 21-day percentile rank 0.05") in llm.calls[0].prompt
    assert data.quote_calls[-1] == (tuple(UNIVERSE), "stock")  # one call; AAMI is in the universe


def test_holding_with_too_few_closes_says_so(tmp_path):
    _db, runner, clock, _llm, _aami = bought(tmp_path)
    runner.market_data.set_bars("AAMI", closes_bars(DAY2.date(), RISING[:12]))
    llm = FakeLLM()
    runner.llm = lambda: llm
    run_at(runner, clock, C, "decide", DAY2)
    assert "  technical analysis: not enough data (12 daily closes)\n" in llm.calls[0].prompt


# ---- prompt content ----

def test_prompt_content(tmp_path):
    db, runner, clock, _llm, _aami = bought(tmp_path)
    runner.market_data.set_bars("AAMI", closes_bars(DAY2.date(), [Decimal(10)] * 30 + [Decimal(20)] * 19
                                                    + [Decimal(19)]))
    runner.market_data.prices["AAMI"] = "45.00"
    llm = FakeLLM()
    runner.llm = lambda: llm
    run_at(runner, clock, C, "decide", DAY2, late=timedelta(minutes=10))  # a late clock: the prompt shows the slot
    cash, [p], _ = account(db)
    prompt = llm.calls[0].prompt
    assert prompt.startswith("Decision time: Wednesday 2027-01-06 09:45 New York time (EST)\n")
    assert "Starting cash: $100,000.00\n" in prompt
    assert f"Cash: ${cash:,}\n" in prompt
    worth = p["quantity"] * Decimal("45.00")
    value = cash + worth
    assert f"Portfolio value: ${value.quantize(Decimal('0.01')):,} " in prompt
    change = worth - p["cost_basis"]
    pct = (change * 100 / p["cost_basis"]).quantize(Decimal("0.01"))
    share = (worth * 100 / value).quantize(Decimal("0.01"))
    stop = (p["average_cost"] * Decimal("0.85")).quantize(Decimal("0.0001"))
    assert (f"- AAMI: 199 shares, average cost ${p['average_cost'].quantize(Decimal('0.0001')):,}, price $45.00,"
            f" value ${worth.quantize(Decimal('0.01')):,}, gain/loss -${abs(change).quantize(Decimal('0.01')):,}"
            f" ({pct}%), {share}% of portfolio value, stop ${stop:,}\n"
            "  technical analysis: HOLD (SMA20 above SMA50 and 21-day percentile rank below 0.75); SMA20 $19.95,"
            " SMA50 $13.98, 21-day percentile rank 0.10\n") in prompt
    for symbol, price in {**PRICES, "AAMI": "45.00"}.items():
        assert f"- {symbol}: ${Decimal(price):,}\n" in prompt.split("## Current prices")[1]
    assert f"\n{len(UNIVERSE) - len(PRICES)} of the {len(UNIVERSE)} listed symbols have no recent price and cannot" \
        " be bought this decision.\n" in prompt
    for text in ("worth more than 20% of portfolio value", "at least 2% of portfolio value", "stop 15% below",
                 "5 bps (0.05%)", "every 30 minutes in market hours", "next market day at 09:45 New York time",
                 "Whole shares only", "rounded down", "To trim, sell part of a holding", "Long only",
                 "No margin or short selling", "Holding cash is allowed", 'An empty "trades" list means hold',
                 "any price, limit or stop you send is ignored", "Sells run before buys", "rejected whole",
                 "only the symbols listed with a price above can be bought", "not an instruction",
                 '"action": "buy", "usd"', '"action": "sell", "quantity"', '"commentary"'):
        assert text.lower() in prompt.lower(), text
    lowered = prompt.lower()
    for text in ("2024", "assume", "mandate", "must buy", "must trade", "have to", "must invest", "must follow"):
        assert text not in lowered, text


def test_holding_without_a_price(tmp_path):
    _db, runner, clock, _llm, p = bought(tmp_path)
    runner.market_data.bad["AAMI"] = None
    llm = FakeLLM({"trades": [buy("AAMI", "10.00")]})
    runner.llm = lambda: llm
    result = run_at(runner, clock, C, "decide", DAY2)
    assert reasons(result) == [(0, "missing_quote")]
    assert (f"- AAMI: 199 shares, average cost ${p['average_cost'].quantize(Decimal('0.0001')):,}, price no data"
            f" (valued at cost), value ${p['cost_basis']:,}, gain/loss unknown, ") in llm.calls[0].prompt


def test_prompt_numbers_come_from_the_constants(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_stocks, "LARGEST_POSITION", Decimal("0.25"))
    monkeypatch.setattr(ai_stocks, "MIN_CASH", Decimal("0.05"))
    monkeypatch.setattr(ai_stocks, "STOP", Decimal("0.125"))
    trades = [buy("AAMI", "25000.01"), buy("AAOI", "25000.00"), buy("AAT", "25000.00"), buy("ABCB", "25000.00"),
              buy("ABG", "20000.01")]
    llm = FakeLLM({"trades": trades})
    _db, runner, clock = setup(tmp_path, llm)
    result = run_at(runner, clock, C, "decide", DAY1)
    prompt = llm.calls[0].prompt
    assert "25% of portfolio value" in prompt and "at least 5% of" in prompt and "stop 12.5% below" in prompt
    assert "20%" not in prompt and "15%" not in prompt
    assert reasons(result) == [(0, "position_limit"), (4, "cash_floor")]


def test_manual_run_prompt_uses_the_clock(tmp_path):
    llm = FakeLLM()
    _db, runner, _clock = setup(tmp_path, llm, now=datetime(2027, 7, 4, 18, 7, tzinfo=UTC))
    assert runner.run_now(C).status == "ok"
    assert llm.calls[0].prompt.startswith("Decision time: Sunday 2027-07-04 14:07 New York time (EDT)\n")


# ---- LLM failures and empty replies ----

def test_empty_trades_is_an_ok_run_with_no_orders(tmp_path):
    client = LLMClient(fake_models(tmp_path), keys=KEYS, session=FakeSession('{"trades": [], "commentary": "x"}'))
    _db, runner, clock = setup(tmp_path, client)
    result = run_at(runner, clock, C, "decide", DAY1)
    assert result.status == "ok" and result.orders == () and result.rejections == ()


@pytest.mark.parametrize(("replies", "error"), [
    (("", ""), "InvalidReplyError: "),
    (("not json", "still not json"), "InvalidReplyError: reply is not JSON"),
    (('{"commentary": "hold"}', '{"trades": "none"}'), "InvalidReplyError: reply rejected by validate"),
    ((requests.Timeout(), requests.Timeout()), "LLMTimeoutError: anthropic claude-test: no reply within"),
])
def test_llm_failures_make_the_run_an_error(tmp_path, replies, error):
    session = FakeSession(*replies)
    client = LLMClient(fake_models(tmp_path), keys=KEYS, session=session)
    db, runner, clock = setup(tmp_path, client)
    before = dump(db, LEDGER_TABLES)
    result = run_at(runner, clock, C, "decide", DAY1)
    assert result.status == "error"
    assert result.error.startswith(error)
    assert runner.runs(C)[0]["error"] == result.error
    assert result.orders == () and result.rejections == ()
    assert runner.run_rejections(result.run_id) == []
    assert dump(db, LEDGER_TABLES) == before
    assert len(session.calls) == 2


def test_fake_timeout_is_an_error_run(tmp_path):
    _db, runner, clock = setup(tmp_path, FakeLLM(LLMTimeoutError("no reply within 120s")))
    result = run_at(runner, clock, C, "decide", DAY1)
    assert result.status == "error" and result.error == "LLMTimeoutError: no reply within 120s"


def test_no_llm_client_is_an_error_run(tmp_path):
    db, runner, clock = setup(tmp_path, None)
    before = dump(db, LEDGER_TABLES)
    result = run_at(runner, clock, C, "decide", DAY1)
    assert result.status == "error" and "no LLM client" in result.error
    assert dump(db, LEDGER_TABLES) == before


# ---- prompt version, state and dry runs ----

def test_prompt_version(tmp_path, monkeypatch):
    versions = {AIStocks(i, s).prompt_version for i, s in SLOTS.items()}
    [version] = versions
    assert len(version) == 12 and int(version, 16) >= 0 and version == version.lower()
    here = ai_stocks.HERE
    for name in ("system.txt", "prompt.txt"):
        folder = tmp_path / name
        folder.mkdir()
        for template in ("system.txt", "prompt.txt"):
            (folder / template).write_bytes((here / template).read_bytes())
        assert _version(monkeypatch, folder) == version
        (folder / name).write_bytes((folder / name).read_bytes() + b" ")
        assert _version(monkeypatch, folder) != version


def _version(monkeypatch, folder):
    monkeypatch.setattr(ai_stocks, "HERE", folder)
    return AIStocks(C, "claude").prompt_version


def state_rows(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT competitor_id, key, value FROM strategy_state").fetchall()
    finally:
        conn.close()


def test_real_decide_run_stores_the_prompt_version(tmp_path):
    db, runner, clock = setup(tmp_path, FakeLLM())
    assert run_at(runner, clock, C, "decide", DAY1).status == "ok"
    version = runner.registry.strategy(C).prompt_version
    assert state_rows(db) == [(C, "prompt_version", json.dumps(version))]


def test_dry_run_records_orders_and_rejections_and_changes_nothing(tmp_path):
    llm = FakeLLM({"trades": [buy("AAMI", "1000.00"), buy("AAPL", "5.00")]})
    db, runner, _clock = setup(tmp_path, llm)
    before = dump(db, LEDGER_TABLES)
    result = runner.run_now(C)
    assert result.status == "ok"
    assert [(o["symbol"], o["status"]) for o in result.orders] == [("AAMI", "dry_run")]
    assert rejections(runner, result.run_id) == [(1, "unknown_symbol", buy("AAPL", "5.00"))]
    assert dump(db, LEDGER_TABLES) == before
    assert state_rows(db) == []
    assert runner.runs(C)[0]["dry_run"] == 1 and llm.calls[0].run_id == result.run_id
