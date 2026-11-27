import dataclasses
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import requests

import worker
from engine import decisions
from engine.ledger import Ledger
from engine.schedule import slots
from llm.client import LLMClient
from llm.errors import LLMTimeoutError
from llm.models import load_models
from llm.usage import UsageStore
from marketdata.alpaca import AlpacaProvider
from marketdata.base import Bar, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar
from strategies import ai_crypto
from strategies.ai_crypto import AICrypto
from tests.llm_fakes import KEYS, FakeSession, write_models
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

C = "ai-claude-crypto"
O = "ai-openai-crypto"
N = "ai-nemotron-crypto"
SLOTS = {C: "claude", O: "openai", N: "nemotron"}
PRICES = {"BTC/USD": "40000.00", "ETH/USD": "2000.00", "SOL/USD": "100.00", "XRP/USD": "0.50",
          "DOGE/USD": "0.08"}
SATURDAY_NOON = datetime(2027, 1, 9, 12, 0, tzinfo=NEW_YORK)
ONE_MINUTE = timedelta(minutes=1)
LEDGER_TABLES = ("cash", "positions", "orders", "fills", "cash_journal", "strategy_state")


class FakeLLM:
    """Answers complete_json with the next reply (a dict, or an exception to raise)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.closed = 0

    def complete_json(self, slot, system, prompt, validate, competitor_id, run_id=None):
        self.calls.append(SimpleNamespace(slot=slot, system=system, prompt=prompt,
                                          competitor_id=competitor_id, run_id=run_id))
        reply = self.replies.pop(0) if self.replies else {"trades": []}
        if isinstance(reply, BaseException):
            raise reply
        validate(reply)
        return SimpleNamespace(data=reply)

    def close(self):
        self.closed += 1


class BadQuotes(FreshQuotes):
    """Fresh quotes, except `bad` replaces the quote of its symbol (None: no quote)."""

    def __init__(self, clock, symbol, bad):
        super().__init__(clock, PRICES)
        self.symbol = symbol
        self.bad = bad

    def latest_quotes(self, symbols, asset_class):
        quotes = super().latest_quotes(symbols, asset_class)
        if self.symbol in quotes:
            if self.bad is None:
                del quotes[self.symbol]
            else:
                quotes[self.symbol] = self.bad(quotes[self.symbol])
        return quotes


BAD_QUOTES = {
    "price 0": lambda q: dataclasses.replace(q, price=Decimal(0)),
    "negative": lambda q: dataclasses.replace(q, price=Decimal(-1)),
    "wrong symbol": lambda q: dataclasses.replace(q, symbol="ETH/USD"),
    "stock": lambda q: dataclasses.replace(q, asset_class="stock"),
    "naive time": lambda q: dataclasses.replace(q, timestamp=q.timestamp.replace(tzinfo=None)),
}


def buy(symbol, usd, **extra):
    return {"symbol": symbol, "action": "buy", "usd": usd, **extra}


def sell(symbol, quantity):
    return {"symbol": symbol, "action": "sell", "quantity": quantity}


def setup(tmp_path, llm=None, ids=(C,), now=SATURDAY_NOON + ONE_MINUTE, market_data=None, prices=PRICES):
    db = make_db(tmp_path)
    clock = FakeClock(now)
    strategies = [AICrypto(i, SLOTS[i]) for i in ids]
    data = market_data(clock) if market_data else FreshQuotes(clock, prices)
    llm_factory = None if llm is None else (lambda: llm)
    runner = make_runner(db, strategies, clock, data, llm=llm_factory)
    return db, runner, clock


def run_at(runner, clock, competitor, schedule, at):
    clock.now = at + ONE_MINUTE
    return runner.run_slot(competitor, schedule, at)


def ledger(db):
    return Ledger(db, SEASON, MarketCalendar(), lambda: SATURDAY_NOON)


def account(db, competitor=C):
    led = ledger(db)
    try:
        return led.cash(competitor), led.positions(competitor), led.fills(competitor)
    finally:
        led.close()


def rejections(runner, run_id):
    return [(r["seq"], r["reason"], json.loads(r["item"])) for r in runner.run_rejections(run_id)]


# ---- schedules and weekend runs ----

def test_schedules_run_every_day_including_weekends_and_holidays():
    strategy = AICrypto(C, "claude")
    decide, stops = strategy.schedules
    calendar = MarketCalendar()
    for day in (date(2027, 1, 9), date(2027, 1, 10), date(2027, 1, 18)):
        start = datetime.combine(day, datetime.min.time(), tzinfo=NEW_YORK)
        found = slots(decide, calendar, start, start + timedelta(days=1))
        assert [s.astimezone(NEW_YORK).hour for s in found] == [0, 4, 8, 12, 16, 20]
        assert len(slots(stops, calendar, start, start + timedelta(days=1))) == 48
    assert slots(decide, calendar, SEASON.start, SEASON.end)[0] == datetime(2027, 1, 4, 12, 0, tzinfo=NEW_YORK)
    assert slots(stops, calendar, SEASON.start, SEASON.end)[0] == datetime(2027, 1, 4, 9, 30, tzinfo=NEW_YORK)


def test_saturday_decision_runs_the_model_and_fills(tmp_path):
    llm = FakeLLM({"trades": [buy("BTC/USD", "1000.00")]})
    _db, runner, clock = setup(tmp_path, llm)
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert result.status == "ok"
    [order] = result.orders
    assert (order["side"], order["symbol"], order["status"]) == ("buy", "BTC/USD", "filled")
    [call] = llm.calls
    assert call.slot == "claude" and call.competitor_id == C and call.run_id == result.run_id
    assert llm.closed == 1


def test_worker_due_slots_start_at_the_season_start(tmp_path):
    _db, runner, clock = setup(tmp_path, FakeLLM())
    w = worker.Worker(runner, runner.registry, SEASON, clock, executor=object())
    due = w.due_slots(C, datetime(2027, 1, 4, 12, 1, tzinfo=NEW_YORK))
    assert due[0] == (datetime(2027, 1, 4, 9, 30, tzinfo=NEW_YORK), "stops")
    assert (datetime(2027, 1, 4, 12, 0, tzinfo=NEW_YORK), "decide") in due
    assert [s for s, name in due if name == "decide"] == [datetime(2027, 1, 4, 12, 0, tzinfo=NEW_YORK)]


# ---- cash floor, limits, symbols, recorded rejections ----

def test_cash_floor_rejection_is_recorded_and_changes_no_cash(tmp_path):
    trades = [buy("BTC/USD", "40000.00"), buy("ETH/USD", "40000.00"), buy("SOL/USD", "18000.01")]
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": trades}))
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert result.status == "ok"
    assert [o["symbol"] for o in result.orders] == ["BTC/USD", "ETH/USD"]
    assert rejections(runner, result.run_id) == [(2, "cash_floor", trades[2])]
    assert [(r["seq"], r["reason"]) for r in result.rejections] == [(2, "cash_floor")]
    cash, positions, fills = account(db)
    assert [p["symbol"] for p in positions] == ["BTC/USD", "ETH/USD"]
    assert cash == SEASON.starting_cash - Decimal(sum(f["gross_cents"] for f in fills)) / 100


def test_position_limit_and_unknown_symbols_are_recorded_and_valid_items_fill(tmp_path):
    trades = [buy("BTC/USD", "40000.01"), buy("BNB/USD", "10.00"), buy("BTC", "10.00"), buy("AAPL", "10.00"),
              buy(7, "10.00"), {"action": "buy", "usd": "10.00"}, buy("ETH/USD", "40000.00"),
              buy("SOL/USD", "100.00")]
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": trades}))
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert rejections(runner, result.run_id) == [
        (0, "position_limit", trades[0]), (1, "unknown_symbol", trades[1]), (2, "unknown_symbol", trades[2]),
        (3, "unknown_symbol", trades[3]), (4, "unknown_symbol", trades[4]), (5, "unknown_symbol", trades[5])]
    assert [(o["symbol"], o["status"]) for o in result.orders] == [("ETH/USD", "filled"), ("SOL/USD", "filled")]
    _, positions, _ = account(db)
    assert [p["symbol"] for p in positions] == ["ETH/USD", "SOL/USD"]


def test_rejected_items_leave_cash_and_positions_unchanged(tmp_path):
    trades = ["junk", {"symbol": "BTC/USD", "action": "hold"}, buy("BTC/USD", "0"), buy("BTC/USD", "-1"),
              buy("BTC/USD", "abc"), buy("BTC/USD", True), buy("BTC/USD", "0.004"),
              {"symbol": "BTC/USD", "action": "buy", "quantity": "1"}, {"symbol": "BTC/USD", "action": "sell",
                                                                         "usd": "10"},
              sell("BTC/USD", "1")]
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": trades}))
    before = dump(db, LEDGER_TABLES)
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert result.status == "ok" and result.orders == ()
    assert [r[1] for r in rejections(runner, result.run_id)] == [
        "invalid_item", "invalid_action"] + ["invalid_amount"] * 7 + ["insufficient_position"]
    assert dump(db, LEDGER_TABLES) == before


def test_decimal_items_are_stored_as_exact_strings(tmp_path):
    item = buy("BTC/USD", Decimal("1E+999999"), note="\ud800", n=Decimal("NaN"))
    _db, runner, clock = setup(tmp_path, FakeLLM({"trades": [item]}))
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    [row] = runner.run_rejections(result.run_id)
    assert row["reason"] == "invalid_amount"
    assert json.loads(row["item"]) == {"symbol": "BTC/USD", "action": "buy", "usd": "1E+999999",
                                       "note": "\ud800", "n": "NaN"}


# ---- fills: model prices, order, fractions ----

def test_model_price_is_ignored(tmp_path):
    trades = [buy("BTC/USD", "1000.00", price="1.00"), buy("ETH/USD", "1000.00", limit="1.00")]
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": trades}))
    run_at(runner, clock, C, "decide", SATURDAY_NOON)
    _, _, fills = account(db)
    assert [(f["symbol"], f["price"]) for f in fills] == [
        ("BTC/USD", Decimal("40000.00") * Decimal("1.0025")), ("ETH/USD", Decimal("2000.00") * Decimal("1.0025"))]


def test_sell_before_buy_and_proceeds_pay_for_the_buy(tmp_path):
    first = [buy("BTC/USD", "40000.00"), buy("ETH/USD", "39000.00"), buy("SOL/USD", "19000.00")]
    db, runner, clock = setup(tmp_path, FakeLLM({"trades": first}))
    assert run_at(runner, clock, C, "decide", SATURDAY_NOON).status == "ok"
    cash, positions, _ = account(db)
    assert cash < Decimal("10000.00")
    btc = next(p for p in positions if p["symbol"] == "BTC/USD")["quantity"]
    runner2_llm = FakeLLM({"trades": [buy("XRP/USD", "10000.00"), sell("BTC/USD", str(btc))]})
    runner.llm = lambda: runner2_llm
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON + timedelta(hours=4))
    assert result.rejections == ()
    assert [(o["seq"], o["side"], o["symbol"], o["status"]) for o in result.orders] == [
        (0, "sell", "BTC/USD", "filled"), (1, "buy", "XRP/USD", "filled")]
    _, positions, _ = account(db)
    assert [p["symbol"] for p in positions] == ["ETH/USD", "SOL/USD", "XRP/USD"]


def test_fractional_fills(tmp_path):
    prices = {**PRICES, "BTC/USD": "43210.98"}
    llm = FakeLLM({"trades": [buy("BTC/USD", "1000.00")]}, {"trades": [sell("BTC/USD", "0.00012345")]})
    db, runner, clock = setup(tmp_path, llm, prices=prices)
    run_at(runner, clock, C, "decide", SATURDAY_NOON)
    run_at(runner, clock, C, "decide", SATURDAY_NOON + timedelta(hours=4))
    _, positions, fills = account(db)
    bought, sold = fills
    assert bought["quantity"].as_tuple().exponent == -8
    assert bought["quantity"] == (Decimal("1000.00") / (Decimal("43210.98") * Decimal("1.0025"))).quantize(
        Decimal("0.00000001"), rounding="ROUND_DOWN")
    assert bought["gross_cents"] <= 100000
    assert sold["side"] == "sell" and sold["quantity"] == Decimal("0.00012345")
    assert positions[0]["quantity"] == bought["quantity"] - Decimal("0.00012345")


# ---- stops ----

def bought_btc(tmp_path, llm=None, market_data=None):
    llm = llm or FakeLLM({"trades": [buy("BTC/USD", "10000.00")]})
    db, runner, clock = setup(tmp_path, llm, market_data=market_data)
    run_at(runner, clock, C, "decide", SATURDAY_NOON)
    _, [position], _ = account(db)
    return db, runner, clock, position


def test_triggered_stop_sells_everything_without_a_model_call(tmp_path):
    db, runner, clock, position = bought_btc(tmp_path)
    llm = runner.llm()
    stop = position["average_cost"] * Decimal("0.85")
    runner.market_data.prices["BTC/USD"] = str(stop.quantize(Decimal("0.01"), rounding="ROUND_DOWN"))
    result = run_at(runner, clock, C, "stops", SATURDAY_NOON + timedelta(minutes=30))
    assert result.status == "ok"
    [order] = result.orders
    assert (order["side"], order["quantity"], order["status"]) == ("sell", position["quantity"], "filled")
    _, positions, fills = account(db)
    assert positions == []
    assert fills[-1]["side"] == "sell" and fills[-1]["quantity"] == position["quantity"]
    assert len(llm.calls) == 1  # only the decision that bought


def test_stop_at_exactly_eighty_five_percent_sells(tmp_path):
    _db, runner, clock, position = bought_btc(tmp_path)
    strategy = runner.registry.strategy(C)
    exact = position["average_cost"] * (1 - ai_crypto.STOP)
    quote = Quote("BTC/USD", "crypto", exact, None, None, clock(), "fake")
    context = SimpleNamespace(
        account=SimpleNamespace(positions=lambda: [position]),
        market_data=SimpleNamespace(latest_quotes=lambda symbols, asset_class: {"BTC/USD": quote}))
    assert [o.side for o in strategy.stops(context)] == ["sell"]
    quote = dataclasses.replace(quote, price=exact + Decimal("0.0001"))
    assert strategy.stops(context) == []


def test_price_just_above_the_stop_sells_nothing(tmp_path):
    db, runner, clock, position = bought_btc(tmp_path)
    stop = position["average_cost"] * Decimal("0.85")
    runner.market_data.prices["BTC/USD"] = str(stop.quantize(Decimal("0.01"), rounding="ROUND_UP")
                                               + Decimal("0.01"))
    result = run_at(runner, clock, C, "stops", SATURDAY_NOON + timedelta(minutes=30))
    assert result.status == "ok" and result.orders == ()
    _, positions, _ = account(db)
    assert positions == [position]


@pytest.mark.parametrize("kind", [None, *BAD_QUOTES])
def test_stop_skips_a_position_without_a_usable_quote(tmp_path, kind):
    db, runner, clock, position = bought_btc(tmp_path)
    crash = {**PRICES, "BTC/USD": "1.00"}
    data = BadQuotes(clock, "BTC/USD", None if kind is None else BAD_QUOTES[kind])
    data.prices = crash
    runner.market_data = data
    result = run_at(runner, clock, C, "stops", SATURDAY_NOON + timedelta(minutes=30))
    assert result.status == "ok" and result.orders == ()
    _, positions, _ = account(db)
    assert positions == [position]


def test_stop_ignores_a_stock_row_of_the_same_symbol(tmp_path):
    db, runner, clock = setup(tmp_path, FakeLLM())
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO positions VALUES (?, 'BTC/USD', 'stock', '2', 1000000)", (C,))
    conn.commit()
    conn.close()
    runner.market_data.prices["BTC/USD"] = "1.00"
    result = run_at(runner, clock, C, "stops", SATURDAY_NOON + timedelta(minutes=30))
    assert result.status == "ok" and result.orders == ()


def test_no_positions_means_no_quote_request(tmp_path):
    _db, runner, clock = setup(tmp_path, FakeLLM())

    def fail(*args):
        raise AssertionError("no quotes needed")

    runner.market_data.latest_quotes = fail
    assert run_at(runner, clock, C, "stops", SATURDAY_NOON).status == "ok"


# ---- one quote rule on every path ----

@pytest.mark.parametrize("kind", list(BAD_QUOTES))
def test_unusable_quote_on_prompt_decision_and_stop(tmp_path, kind):
    llm = FakeLLM({"trades": [buy("SOL/USD", "1000.00")]}, {"trades": [buy("SOL/USD", "10.00")]})
    db, runner, clock = setup(tmp_path, llm)
    run_at(runner, clock, C, "decide", SATURDAY_NOON)  # buys SOL with a good quote
    _, [sol], _ = account(db)
    runner.market_data = BadQuotes(clock, "SOL/USD", BAD_QUOTES[kind])
    runner.market_data.prices = {**PRICES, "SOL/USD": "1.00"}  # far below the stop
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON + timedelta(hours=4))
    assert [(r["seq"], r["reason"]) for r in result.rejections] == [(0, "missing_quote")]
    assert result.orders == ()
    prompt = llm.calls[-1].prompt
    assert "- SOL/USD: no data\n" in prompt
    assert "- SOL/USD: quantity " in prompt and "price no data (valued at cost)" in prompt
    result = run_at(runner, clock, C, "stops", SATURDAY_NOON + timedelta(hours=4, minutes=30))
    assert result.status == "ok" and result.orders == ()
    _, positions, _ = account(db)
    assert positions == [sol]


# ---- prompts ----

def forbidden_words():
    models = load_models(ROOT / "config" / "models.toml")
    words = [C, O, N, "ai-", *models.slots]
    for slot in models.slots.values():
        words += [slot.primary.model, slot.primary.provider]
    return words


def test_three_competitors_send_identical_prompts(tmp_path):
    llm = FakeLLM()
    llm.replies = [{"trades": [buy("BTC/USD", "1000.00"), sell("ETH/USD", "1")]}] * 3
    _db, runner, clock = setup(tmp_path, llm, ids=(C, O, N))
    for competitor in (C, O, N):
        run_at(runner, clock, competitor, "decide", SATURDAY_NOON)
    for competitor in (C, O, N):
        run_at(runner, clock, competitor, "decide", SATURDAY_NOON + timedelta(hours=4))
    calls = llm.calls
    assert [c.slot for c in calls] == ["claude", "openai", "nemotron"] * 2
    assert [c.competitor_id for c in calls] == [C, O, N] * 2
    assert calls[0].system == calls[3].system
    for group in (calls[0:3], calls[3:6]):
        assert len({c.prompt for c in group}) == 1
        assert len({c.system for c in group}) == 1
    assert calls[0].prompt != calls[3].prompt  # the second shows the BTC holding
    assert "- BTC/USD: quantity " in calls[3].prompt
    for call in calls:
        text = (call.system + call.prompt).lower()
        for word in forbidden_words():
            assert word.lower() not in text, word


def test_different_cash_gives_a_different_prompt(tmp_path):
    llm = FakeLLM({"trades": [buy("BTC/USD", "1000.00")]}, {"trades": []})
    _db, runner, clock = setup(tmp_path, llm, ids=(C, O))
    run_at(runner, clock, C, "decide", SATURDAY_NOON)
    run_at(runner, clock, O, "decide", SATURDAY_NOON)
    run_at(runner, clock, C, "decide", SATURDAY_NOON + timedelta(hours=4))
    run_at(runner, clock, O, "decide", SATURDAY_NOON + timedelta(hours=4))
    assert llm.calls[0].prompt == llm.calls[1].prompt
    assert llm.calls[2].prompt != llm.calls[3].prompt
    assert "Cash: $100,000.00\n" in llm.calls[3].prompt
    assert "Cash: $100,000.00\n" not in llm.calls[2].prompt


def bars(day, count):
    return [Bar(day - timedelta(days=i), Decimal(f"{100 + i}.5"), Decimal(f"{110 + i}.25"), Decimal(f"{90 + i}"),
                Decimal(f"{105 + i}.75"), Decimal(1000)) for i in range(count, 0, -1)]


def test_prompt_content(tmp_path):
    llm = FakeLLM({"trades": [buy("BTC/USD", "10000.00")]}, {"trades": []})
    db, runner, clock = setup(tmp_path, llm)
    day = SATURDAY_NOON.astimezone(UTC).date()
    for symbol in ("BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"):
        runner.market_data.set_bars(symbol, bars(day, 15))  # one more than the 14 days asked for
    run_at(runner, clock, C, "decide", SATURDAY_NOON)
    clock.now = SATURDAY_NOON + timedelta(hours=4, minutes=10)  # a late clock: the prompt shows the slot
    runner.run_slot(C, "decide", SATURDAY_NOON + timedelta(hours=4))
    cash, [btc], _ = account(db)
    prompt = llm.calls[1].prompt
    assert prompt.startswith("Decision time: Saturday 2027-01-09 16:00 New York time (EST)\n")
    assert "Starting cash: $100,000.00\n" in prompt
    assert f"Cash: ${cash:,}\n" in prompt
    value = (cash + btc["quantity"] * Decimal("40000.00")).quantize(Decimal("0.01"))
    assert f"Portfolio value: ${value:,} " in prompt
    stop = (btc["average_cost"] * Decimal("0.85")).quantize(Decimal("0.0001"))
    assert (f"- BTC/USD: quantity {btc['quantity']}, average cost ${btc['average_cost'].quantize(Decimal('0.0001')):,},"
            f" price $40,000.00, value ${(btc['quantity'] * 40000).quantize(Decimal('0.01')):,}, ") in prompt
    assert f"stop ${stop:,}\n" in prompt
    for symbol, price in PRICES.items():
        assert f"- {symbol}: ${Decimal(price):,}\n" in prompt
    history = prompt.split("## Recent daily prices")[1].split("## Rules")[0]
    assert history.count("BTC/USD (date open high low close):") == 1
    btc_days = [line.split()[0] for line in history.split("DOGE")[0].split("ETH/USD")[0].splitlines()
                if line.startswith("  ")]
    assert btc_days == [(day - timedelta(days=i)).isoformat() for i in range(14, 0, -1)]
    assert f"  {(day - timedelta(days=1)).isoformat()} 101.5 111.25 91 106.75\n" in history
    assert "DOGE/USD: no data" in history
    for text in ("40% of portfolio value", "at least 2% of portfolio value", "stop 15% below",
                 "25 basis points (0.25%)", "every 30 minutes", "in 4 hours",
                 "BTC/USD, ETH/USD, SOL/USD, XRP/USD, DOGE/USD", "Fractional units are allowed",
                 "Long only", "No leverage", "Holding cash is allowed", 'An empty "trades" list means hold',
                 '"action": "buy", "usd"', '"action": "sell", "quantity"', '"commentary"'):
        assert text in prompt, text
    lowered = prompt.lower()
    for text in ("2024", "must buy", "must trade", "have to", "must invest", "assume"):
        assert text not in lowered, text


def test_prompt_numbers_come_from_the_constants(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_crypto, "LARGEST_POSITION", Decimal("0.35"))
    monkeypatch.setattr(ai_crypto, "MIN_CASH", Decimal("0.05"))
    monkeypatch.setattr(ai_crypto, "STOP", Decimal("0.125"))
    llm = FakeLLM({"trades": [buy("BTC/USD", "35000.01"), buy("ETH/USD", "35000.00"), buy("SOL/USD", "25000.00"),
                              buy("XRP/USD", "35000.00"), buy("DOGE/USD", "0.01")]})
    _db, runner, clock = setup(tmp_path, llm)
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    prompt = llm.calls[0].prompt
    assert "35% of portfolio value" in prompt and "at least 5% of" in prompt and "stop 12.5% below" in prompt
    assert "40%" not in prompt and "15%" not in prompt
    assert [(r["seq"], r["reason"]) for r in result.rejections] == [(0, "position_limit"), (4, "cash_floor")]


def test_manual_run_prompt_uses_the_clock(tmp_path):
    llm = FakeLLM()
    _db, runner, _clock = setup(tmp_path, llm, now=datetime(2027, 7, 4, 18, 7, tzinfo=UTC))
    assert runner.run_now(C).status == "ok"
    assert llm.calls[0].prompt.startswith("Decision time: Sunday 2027-07-04 14:07 New York time (EDT)\n")


def test_prompt_is_byte_identical_for_identical_inputs():
    strategy = AICrypto(C, "claude")
    at = SATURDAY_NOON
    quotes = {s: Quote(s, "crypto", Decimal(p), None, None, at, "fake") for s, p in PRICES.items()}
    positions = [{"symbol": "ETH/USD", "asset_class": "crypto", "quantity": Decimal("1.5"),
                  "cost_basis": Decimal("3000.00"), "average_cost": Decimal(2000)}]
    args = (at, Decimal("100000.00"), Decimal("97000.00"), positions, quotes, {}, 25)
    assert strategy.prompt(*args) == AICrypto(O, "openai").prompt(*args)
    with pytest.raises(TypeError, match="float"):
        strategy.prompt(at, Decimal("100000.00"), Decimal("97000.00"), positions, quotes,
                        {"BTC/USD": [Bar(at.date(), 1.5, Decimal(1), Decimal(1), Decimal(1), Decimal(1))]}, 25)


# ---- LLM failures ----

@pytest.mark.parametrize(("replies", "error"), [
    (("not json", "still not json"), "InvalidReplyError: reply is not JSON"),
    (('{"commentary": "hold"}', '{"trades": "none"}'), "InvalidReplyError: reply rejected by validate"),
    ((requests.Timeout(), requests.Timeout()), "LLMTimeoutError: anthropic claude-test: no reply within"),
])
def test_llm_failures_make_the_run_an_error(tmp_path, replies, error):
    session = FakeSession(*replies)
    client = LLMClient(fake_models(tmp_path), keys=KEYS, session=session)
    db, runner, clock = setup(tmp_path, client)
    before = dump(db, LEDGER_TABLES)
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert result.status == "error"
    assert result.error.startswith(error)
    assert runner.runs(C)[0]["error"] == result.error
    assert result.orders == () and result.rejections == ()
    assert runner.run_rejections(result.run_id) == []
    assert dump(db, LEDGER_TABLES) == before
    assert len(session.calls) == 2


def test_fake_timeout_error_is_an_error_run(tmp_path):
    _db, runner, clock = setup(tmp_path, FakeLLM(LLMTimeoutError("no reply within 120s")))
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert result.status == "error" and result.error == "LLMTimeoutError: no reply within 120s"


def test_empty_trades_is_an_ok_run_with_no_orders(tmp_path):
    client = LLMClient(fake_models(tmp_path), keys=KEYS, session=FakeSession('{"trades": [], "commentary": "x"}'))
    _db, runner, clock = setup(tmp_path, client)
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert result.status == "ok" and result.orders == () and result.rejections == ()


def test_no_llm_client_is_an_error_run(tmp_path):
    db, runner, clock = setup(tmp_path, None)
    before = dump(db, LEDGER_TABLES)
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert result.status == "error" and "no LLM client" in result.error
    assert dump(db, LEDGER_TABLES) == before
    assert run_at(runner, clock, C, "stops", SATURDAY_NOON + timedelta(minutes=30)).status == "ok"


# ---- usage and threads ----

def test_build_llm_stores_usage_with_the_run_and_is_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "MODELS_FILE", write_models(tmp_path / "models.toml"))
    db, runner, clock = setup(tmp_path)
    factory = worker.build_llm(db, clock, keys=KEYS, session=FakeSession(default='{"trades": []}'))
    made = []

    def spy():
        made.append(factory())
        return made[-1]

    runner.llm = spy
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert result.status == "ok"
    store = UsageStore(db, clock)
    try:
        [row] = store.calls(C, run_id=result.run_id)
    finally:
        store.close()
    assert (row["competitor_id"], row["slot"], row["model"], row["outcome"]) == (C, "claude", "claude-test", "ok")
    assert row["run_id"] == str(result.run_id)
    assert row["prompt"].startswith("Decision time: Saturday 2027-01-09 12:00")
    [client] = made
    with pytest.raises(sqlite3.ProgrammingError):
        client.usage.conn.execute("SELECT 1")


def test_two_strategies_on_worker_threads_both_record_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "MODELS_FILE", write_models(tmp_path / "models.toml"))
    season = dataclasses.replace(SEASON, start=SATURDAY_NOON)
    db, runner, clock = setup(tmp_path, ids=(C, O), now=SATURDAY_NOON + ONE_MINUTE)
    runner.season = season
    runner.llm = worker.build_llm(db, clock, keys=KEYS, session=FakeSession(default='{"trades": []}'))
    w = worker.Worker(runner, runner.registry, season, clock, executor=ThreadPoolExecutor(max_workers=2))
    w.tick()
    w.shutdown()
    for competitor in (C, O):
        assert sorted((r["schedule"], r["status"]) for r in runner.runs(competitor)) == [
            ("decide", "ok"), ("stops", "ok")]
    store = UsageStore(db, clock)
    try:
        assert [r["slot"] for r in store.calls(C)] == ["claude"]
        assert [r["slot"] for r in store.calls(O)] == ["openai"]
    finally:
        store.close()


def test_build_llm_loads_the_models_file_once_at_startup(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "MODELS_FILE", tmp_path / "none.toml")
    with pytest.raises(OSError):
        worker.build_llm(tmp_path / "x.db", FakeClock(SATURDAY_NOON))
    path = write_models(tmp_path / "models.toml")
    monkeypatch.setattr(worker, "MODELS_FILE", path)
    db = make_db(tmp_path)
    factory = worker.build_llm(db, FakeClock(SATURDAY_NOON), keys=KEYS, session=FakeSession())
    path.write_text("junk")  # later edits do not reach a running worker
    client = factory()
    try:
        assert client.client.models.slots["claude"].primary.model == "claude-test"
        assert client.client.keys == KEYS
    finally:
        client.close()


# ---- dry run ----

def test_dry_run_records_orders_and_rejections_and_changes_nothing(tmp_path):
    llm = FakeLLM({"trades": [buy("BTC/USD", "1000.00"), buy("BNB/USD", "5.00")]})
    db, runner, _clock = setup(tmp_path, llm)
    before = dump(db, LEDGER_TABLES)
    result = runner.run_now(C)
    assert result.status == "ok"
    assert [(o["symbol"], o["status"]) for o in result.orders] == [("BTC/USD", "dry_run")]
    assert rejections(runner, result.run_id) == [(1, "unknown_symbol", buy("BNB/USD", "5.00"))]
    assert [r["reason"] for r in result.rejections] == ["unknown_symbol"]
    assert dump(db, LEDGER_TABLES) == before
    assert runner.runs(C)[0]["dry_run"] == 1 and runner.runs(C)[0]["slot_at"] is None
    assert llm.calls[0].run_id == result.run_id


def test_slippage_comes_from_the_runners_season(tmp_path):
    season = dataclasses.replace(SEASON, slippage_bps={"stock": 5, "crypto": 500})
    db = make_db(tmp_path, season)
    clock = FakeClock(SATURDAY_NOON + ONE_MINUTE)
    first = [buy("BTC/USD", "38000.00"), buy("ETH/USD", "38000.00"), buy("SOL/USD", "22000.00")]
    llm = FakeLLM({"trades": first})
    runner = make_runner(db, [AICrypto(C, "claude")], clock, FreshQuotes(clock, PRICES), season, lambda: llm)
    run_at(runner, clock, C, "decide", SATURDAY_NOON)
    led = Ledger(db, season, MarketCalendar(), clock)
    try:
        cash, positions, fills = led.cash(C), led.positions(C), led.fills(C)
    finally:
        led.close()
    assert fills[0]["price"] == Decimal("40000.00") * Decimal("1.05")  # the ledger used 500 bps
    btc = next(p for p in positions if p["symbol"] == "BTC/USD")["quantity"]
    quotes = {s: Quote(s, "crypto", Decimal(p), None, None, clock(), "fake") for s, p in PRICES.items()}
    value = decisions.portfolio_value(cash, positions, quotes, "crypto")
    proceeds = (btc * Decimal("40000.00") * Decimal("0.95")).quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    usd = (cash + proceeds - Decimal("0.02") * value).quantize(Decimal("0.01"), rounding="ROUND_DOWN") + Decimal("0.01")
    trades = [buy("XRP/USD", str(usd)), sell("BTC/USD", str(btc))]

    def check(bps):
        return decisions.decide(trades, asset_class="crypto", symbols=list(PRICES), cash=cash, positions=positions,
                                quotes=quotes, slippage_bps=bps, max_position=Decimal("0.40"),
                                min_cash=Decimal("0.02")).rejections

    assert check(25) == ()  # affordable if the strategy assumed the default 25 bps
    llm.replies = [{"trades": trades}]
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON + timedelta(hours=4))
    assert [(r["seq"], r["reason"]) for r in result.rejections] == [(0, "cash_floor")]
    assert [(o["side"], o["symbol"]) for o in result.orders] == [("sell", "BTC/USD")]
    assert "500 basis points (5%)" in llm.calls[-1].prompt
    assert "25 basis points" not in llm.calls[-1].prompt


# ---- crypto quotes from the Alpaca bid/ask midpoint ----

class AlpacaBook:
    """An AlpacaProvider over a fake session answering from `book`.

    book: {symbol: latestQuote dict}, where "age" becomes "t" (the clock's time
    minus age) when asked. Each snapshot also carries a fresh last trade at
    TRADE_PRICE, so a test fails if that trade is ever used.
    """

    TRADE_PRICE = "30000.00"

    def __init__(self, clock):
        self.clock = clock
        self.book = {s: self.quote(p, p) for s, p in PRICES.items()}
        self.provider = AlpacaProvider("key", "secret", session=self)
        self.provider.calls = []

    def quote(self, bid, ask, age=timedelta(0)):
        return {"bp": bid, "ap": ask, "age": age}

    def latest_quote(self, symbol):
        quote = dict(self.book[symbol])
        if "age" in quote:
            quote["t"] = (self.clock() - quote.pop("age")).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        return quote

    def get(self, url, params=None, headers=None, timeout=None):
        assert url.startswith("https://data.alpaca.markets/v1beta3/crypto/us/")
        if url.endswith("/bars"):
            return SimpleNamespace(status_code=200, headers={}, text=json.dumps({"bars": {}}))
        trade = {"p": self.TRADE_PRICE, "t": self.clock().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        snapshots = {s: {"latestTrade": trade, "latestQuote": self.latest_quote(s)}
                     for s in params["symbols"].split(",") if s in self.book}
        return SimpleNamespace(status_code=200, headers={}, text=json.dumps({"snapshots": snapshots}))


def alpaca_setup(tmp_path, llm):
    books = []

    def market_data(clock):
        books.append(AlpacaBook(clock))
        return books[0].provider

    db, runner, clock = setup(tmp_path, llm, market_data=market_data)
    return db, runner, clock, books[0]


def test_prompt_checks_fills_and_stops_use_the_bid_ask_midpoint(tmp_path):
    llm = FakeLLM({"trades": [buy("BTC/USD", "1000.00")]})
    db, runner, clock, book = alpaca_setup(tmp_path, llm)
    book.book["BTC/USD"] = book.quote("39990.00", "40010.00")
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert [o["status"] for o in result.orders] == ["filled"]
    assert "- BTC/USD: $40,000.00\n" in llm.calls[0].prompt
    assert "30,000" not in llm.calls[0].prompt
    _, [position], [fill] = account(db)
    assert fill["price"] == Decimal("40000.00") * Decimal("1.0025")

    # The last trade (30000.00) is far below the stop; the midpoint just above it sells nothing.
    stop = position["average_cost"] * (1 - ai_crypto.STOP)
    above = str(stop.quantize(Decimal("0.01"), rounding="ROUND_UP") + Decimal("0.01"))
    book.book["BTC/USD"] = book.quote(above, above)
    assert run_at(runner, clock, C, "stops", SATURDAY_NOON + timedelta(minutes=30)).orders == ()

    below = stop.quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    book.book["BTC/USD"] = book.quote(str(below - Decimal("1.00")), str(below + Decimal("1.00")))
    [order] = run_at(runner, clock, C, "stops", SATURDAY_NOON + timedelta(hours=1)).orders
    assert (order["side"], order["status"]) == ("sell", "filled")
    _, positions, fills = account(db)
    assert positions == [] and fills[-1]["price"] == below * Decimal("0.9975")


BAD_BOOKS = {
    "no latestQuote": None,
    "no bid": {"ap": "2000.00"},
    "no ask": {"bp": "2000.00"},
    "bid 0": {"bp": 0, "ap": "2000.00"},
    "ask 0": {"bp": "2000.00", "ap": 0},
    "negative bid": {"bp": -1, "ap": "2000.00"},
    "NaN ask": {"bp": "2000.00", "ap": float("nan")},
    "infinite bid": {"bp": float("inf"), "ap": "2000.00"},
    "text bid": {"bp": "abc", "ap": "2000.00"},
    "bool ask": {"bp": "2000.00", "ap": True},
    "crossed": {"bp": "2000.02", "ap": "2000.01"},
    "no time": {"bp": "2000.00", "ap": "2000.02"},
    "bad time": {"bp": "2000.00", "ap": "2000.02", "t": "yesterday"},
    "number time": {"bp": "2000.00", "ap": "2000.02", "t": 1799539200},
}


@pytest.mark.parametrize("kind", list(BAD_BOOKS))
def test_unusable_bid_ask_is_no_quote_and_never_the_last_trade(tmp_path, kind):
    llm = FakeLLM({"trades": [buy("ETH/USD", "1000.00"), buy("SOL/USD", "1000.00")]})
    _db, runner, clock, book = alpaca_setup(tmp_path, llm)
    bad = BAD_BOOKS[kind]
    if bad is None:
        book.book["ETH/USD"] = {}
    elif kind.endswith("time"):
        book.book["ETH/USD"] = bad
    else:
        book.book["ETH/USD"] = {**bad, "age": timedelta(0)}
    assert "ETH/USD" not in book.provider.latest_quotes(["ETH/USD"], "crypto")
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert [(r["seq"], r["reason"]) for r in result.rejections] == [(0, "missing_quote")]
    assert [(o["symbol"], o["status"]) for o in result.orders] == [("SOL/USD", "filled")]
    assert "- ETH/USD: no data\n" in llm.calls[0].prompt


def test_locked_bid_ask_is_usable(tmp_path):
    _db, _runner, clock, book = alpaca_setup(tmp_path, FakeLLM())
    book.book["ETH/USD"] = book.quote("2000.01", "2000.01")
    quote = book.provider.latest_quotes(["ETH/USD"], "crypto")["ETH/USD"]
    assert (quote.price, quote.bid, quote.ask) == (Decimal("2000.01"), Decimal("2000.01"), Decimal("2000.01"))
    assert quote.timestamp == clock().astimezone(UTC)


def test_old_bid_ask_is_stale_even_with_a_fresh_trade(tmp_path):
    llm = FakeLLM({"trades": [buy("ETH/USD", "1000.00"), buy("SOL/USD", "1000.00")]})
    _db, runner, clock, book = alpaca_setup(tmp_path, llm)
    book.book["ETH/USD"] = book.quote("1999.00", "2001.00", age=timedelta(seconds=301))
    book.book["SOL/USD"] = book.quote("99.00", "101.00", age=timedelta(seconds=300))
    result = run_at(runner, clock, C, "decide", SATURDAY_NOON)
    assert [(o["symbol"], o["status"], o["reject_reason"]) for o in result.orders] == [
        ("ETH/USD", "rejected", "stale_quote"), ("SOL/USD", "filled", None)]
