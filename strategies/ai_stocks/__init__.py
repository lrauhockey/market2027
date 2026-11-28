"""AI stock portfolios: one strategy, one model slot per competitor (PLAN section 4).

`decide` (09:45 New York each trading day) asks the slot's model for trades with
the prompt in prompt.txt; engine/decisions.py checks them. `stops` (every 30
minutes in market hours) sells a whole holding at or below 15% under its average
cost, with no model call. The three competitors differ only in id and slot.
"""
import hashlib
from datetime import UTC, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from engine import decisions
from engine.schedule import market_days, market_interval
from engine.strategy import Order, Strategy
from marketdata.calendar import NEW_YORK
from marketdata.universe import load_universe
from strategies.ai_stocks import technical
from strategies.prompt_text import (
    CENT,
    fill,
    new_york_time,
    number,
    percent,
    unit_usd,
    usd,
)

HERE = Path(__file__).resolve().parent
ASSET_CLASS = "stock"
LARGEST_POSITION = Decimal("0.20")  # of portfolio value
MIN_CASH = Decimal("0.02")  # of portfolio value
STOP = Decimal("0.15")  # below average cost
DECIDE_AT = time(9, 45)  # New York
STOP_MINUTES = 30
HISTORY_DAYS = 120  # calendar days of daily bars for the technical analysis


def _signed_usd(value):
    return ("-" if value < 0 else "+") + usd(abs(value))


def _signed_percent(value):
    return ("-" if value < 0 else "+") + format(abs(value).quantize(CENT, ROUND_HALF_UP), "f")


def _analysis_line(closes):
    analysis = technical.analyze(closes)
    if analysis is None:
        return f"technical analysis: not enough data ({len(closes)} daily closes)"
    return (f"technical analysis: {analysis.signal} ({analysis.reason}); SMA20 {usd(analysis.sma20)},"
            f" SMA50 {usd(analysis.sma50)}, 21-day percentile rank"
            f" {format(analysis.rank.quantize(CENT, ROUND_HALF_UP), 'f')}")


class AIStocks(Strategy):
    def __init__(self, competitor_id, slot):
        self.id = competitor_id
        self.slot = slot
        self.schedules = (market_days("decide", DECIDE_AT), market_interval("stops", STOP_MINUTES))
        self.symbols = tuple(load_universe("small_mid"))
        system = (HERE / "system.txt").read_bytes()
        prompt = (HERE / "prompt.txt").read_bytes()
        self.system_template = system.decode()
        self.prompt_template = prompt.decode()
        self.prompt_version = hashlib.sha256(system + b"\0" + prompt).hexdigest()[:12]

    def run(self, context):
        if context.schedule == "decide":
            return self.decide(context)
        if context.schedule == "stops":
            return self.stops(context)
        raise ValueError(f"unknown schedule {context.schedule!r}")

    def decide(self, context):
        if context.llm is None:
            raise RuntimeError("no LLM client: the runner was built without llm")
        account = context.account
        cash = account.cash()
        positions = account.positions()
        mine = decisions.held(positions, ASSET_CLASS)
        held_symbols = [p["symbol"] for p in mine]
        # The ledger's season, so the prompt and checks match fills.
        slippage_bps = account.slippage_bps(ASSET_CLASS)
        stale_seconds = account.stale_quote_seconds(ASSET_CLASS)
        wanted = list(dict.fromkeys([*self.symbols, *held_symbols]))
        all_quotes = context.market_data.latest_quotes(wanted, ASSET_CLASS)
        buyable = self.buyable(all_quotes, context.clock(), stale_seconds)
        given = {*held_symbols, *buyable}
        quotes = {s: all_quotes[s] for s in wanted if s in all_quotes and s in given}
        at = context.slot_at if context.slot_at is not None else context.clock()
        day = at.astimezone(NEW_YORK).date()
        closes = {}
        if held_symbols:
            end = day - timedelta(days=1)  # completed sessions only
            bars = context.market_data.daily_bars(held_symbols, ASSET_CLASS, end - timedelta(days=HISTORY_DAYS), end)
            for symbol in held_symbols:
                rows = sorted((b for b in bars.get(symbol, []) if b.day < day), key=lambda b: b.day)
                closes[symbol] = [b.close for b in rows]
        system = fill(self.system_template, {})
        prompt = self.prompt(at, account.starting_cash(), cash, positions, quotes, buyable, closes,
                             slippage_bps, stale_seconds)
        result = context.llm.complete_json(
            self.slot, system, prompt, decisions.validate_reply,
            competitor_id=context.competitor_id, run_id=context.run_id,
        )
        decision = decisions.decide(
            result.data["trades"], asset_class=ASSET_CLASS, symbols=self.symbols, cash=cash,
            positions=positions, quotes=quotes, slippage_bps=slippage_bps,
            max_position=LARGEST_POSITION, min_cash=MIN_CASH,
        )
        for seq, item, reason in decision.rejections:
            context.reject(seq, item, reason)
        context.state.set("prompt_version", self.prompt_version)
        return list(decision.orders)

    def buyable(self, quotes, now, stale_seconds):
        """Universe symbols, in file order, with a usable quote no older than the ledger allows."""
        limit = timedelta(seconds=stale_seconds)
        now = now.astimezone(UTC)
        return [s for s in self.symbols if decisions.usable_price(quotes, s, ASSET_CLASS) is not None
                and now - quotes[s].timestamp.astimezone(UTC) <= limit]

    def prompt(self, at, starting_cash, cash, positions, quotes, buyable, closes, slippage_bps, stale_seconds):
        """The filled prompt: identical inputs give identical text.

        `quotes`: the held and buyable symbols' quotes; `buyable`: symbols in
        universe order; `closes`: {held symbol: [daily close, oldest first]}.
        """
        value = decisions.portfolio_value(cash, positions, quotes, ASSET_CLASS)
        holdings = []
        for p in decisions.held(positions, ASSET_CLASS):
            price = decisions.usable_price(quotes, p["symbol"], ASSET_CLASS)
            worth = p["cost_basis"] if price is None else p["quantity"] * price
            share = "0" if value <= 0 else format((worth * 100 / value).quantize(CENT, ROUND_HALF_UP), "f")
            if price is None:
                shown, gain = "no data (valued at cost)", "gain/loss unknown"
            else:
                change = worth - p["cost_basis"]
                ratio = Decimal(0) if p["cost_basis"] <= 0 else change * 100 / p["cost_basis"]
                shown, gain = "$" + format(price, ","), f"gain/loss {_signed_usd(change)} ({_signed_percent(ratio)}%)"
            holdings.append(
                f"- {p['symbol']}: {number(p['quantity'])} shares, average cost {unit_usd(p['average_cost'])},"
                f" price {shown}, value {usd(worth)}, {gain}, {share}% of portfolio value,"
                f" stop {unit_usd(p['average_cost'] * (1 - STOP))}\n"
                f"  {_analysis_line(closes.get(p['symbol'], []))}"
            )
        prices = [f"- {s}: ${format(decisions.usable_price(quotes, s, ASSET_CLASS), ',')}" for s in buyable]
        missing = len(self.symbols) - len(buyable)
        return fill(self.prompt_template, {
            "decision_time": new_york_time(at),
            "starting_cash": usd(starting_cash),
            "cash": usd(cash),
            "portfolio_value": usd(value),
            "holdings": "\n".join(holdings) or "None: all cash.",
            "high_rank": number(technical.HIGH_RANK),
            "low_rank": number(technical.LOW_RANK),
            "stale_seconds": number(stale_seconds),
            "prices": "\n".join(prices) or "None.",
            "missing": f"{missing} of the {len(self.symbols)} listed symbols have no recent price"
                       " and cannot be bought this decision.",
            "max_position": percent(LARGEST_POSITION),
            "min_cash": percent(MIN_CASH),
            "stop": percent(STOP),
            "slippage_bps": number(slippage_bps),
            "slippage_percent": percent(Decimal(slippage_bps) / 10000),
            "stop_minutes": number(STOP_MINUTES),
            "decide_time": f"{DECIDE_AT:%H:%M}",
        })

    def stops(self, context):
        mine = decisions.held(context.account.positions(), ASSET_CLASS)
        if not mine:
            return []
        quotes = context.market_data.latest_quotes([p["symbol"] for p in mine], ASSET_CLASS)
        orders = []
        for p in mine:
            price = decisions.usable_price(quotes, p["symbol"], ASSET_CLASS)
            if price is not None and price <= p["average_cost"] * (1 - STOP):
                orders.append(Order(p["symbol"], ASSET_CLASS, "sell", quantity=p["quantity"]))
        return orders
