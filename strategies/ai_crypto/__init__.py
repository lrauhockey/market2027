"""AI crypto portfolios: one strategy, one model slot per competitor (PLAN section 4).

`decide` (every 4 hours, every day) asks the slot's model for trades with the
prompt in prompt.txt; engine/decisions.py checks them. `stops` (every 30
minutes) sells a whole holding at or below 15% under its average cost, with no
model call. The three competitors differ only in id and slot.
"""
import re
from datetime import UTC, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from engine import decisions
from engine.schedule import every_day
from engine.season import load_season
from engine.strategy import Order, Strategy
from marketdata.calendar import NEW_YORK
from marketdata.universe import load_universe

HERE = Path(__file__).resolve().parent
SEASON_FILE = HERE.parent.parent / "config" / "season.toml"
ASSET_CLASS = "crypto"
LARGEST_POSITION = Decimal("0.40")  # of portfolio value
MIN_CASH = Decimal("0.02")  # of portfolio value
STOP = Decimal("0.15")  # below average cost
HISTORY_DAYS = 14
DECIDE_MINUTES = 240
STOP_MINUTES = 30
CENT = Decimal("0.01")
UNIT = Decimal("0.0001")  # shown precision of average costs and stop prices
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def fill(template, values):
    """Replace each {{name}} in `template`; an unknown name raises KeyError."""
    return PLACEHOLDER.sub(lambda m: values[m.group(1)], template)


def _number(value):
    """Exact text of a Decimal or int; anything else (a float) raises."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise TypeError(f"prompt number must be Decimal or int, not {type(value).__name__}")
    return str(value)


def _usd(value):
    return "$" + format(Decimal(value).quantize(CENT, ROUND_HALF_UP), ",")


def _unit_usd(value):
    return "$" + format(Decimal(value).quantize(UNIT, ROUND_HALF_UP), ",")


def _percent(fraction):
    return format((fraction * 100).normalize(), "f")


def _time(at):
    local = at.astimezone(NEW_YORK)
    return f"{WEEKDAYS[local.weekday()]} {local:%Y-%m-%d %H:%M} New York time ({local:%Z})"


class AICrypto(Strategy):
    def __init__(self, competitor_id, slot):
        self.id = competitor_id
        self.slot = slot
        self.schedules = (every_day("decide", DECIDE_MINUTES), every_day("stops", STOP_MINUTES))
        self.symbols = tuple(load_universe("crypto"))
        # The ledger's slippage for crypto (config/season-dev.toml uses the same value).
        self.slippage_bps = load_season(SEASON_FILE).slippage_bps[ASSET_CLASS]
        self.system_template = (HERE / "system.txt").read_text()
        self.prompt_template = (HERE / "prompt.txt").read_text()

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
        symbols = list(self.symbols)
        quotes = context.market_data.latest_quotes(symbols, ASSET_CLASS)
        at = context.slot_at if context.slot_at is not None else context.clock()
        day = at.astimezone(UTC).date()
        bars = context.market_data.daily_bars(symbols, ASSET_CLASS, day - timedelta(days=HISTORY_DAYS), day)
        system = fill(self.system_template, {})
        prompt = self.prompt(at, account.starting_cash(), cash, positions, quotes, bars)
        result = context.llm.complete_json(
            self.slot, system, prompt, decisions.validate_reply,
            competitor_id=context.competitor_id, run_id=context.run_id,
        )
        decision = decisions.decide(
            result.data["trades"], asset_class=ASSET_CLASS, symbols=self.symbols, cash=cash,
            positions=positions, quotes=quotes, slippage_bps=self.slippage_bps,
            max_position=LARGEST_POSITION, min_cash=MIN_CASH,
        )
        for seq, item, reason in decision.rejections:
            context.reject(seq, item, reason)
        return list(decision.orders)

    def prompt(self, at, starting_cash, cash, positions, quotes, bars):
        """The filled prompt: identical inputs give identical text."""
        value = decisions.portfolio_value(cash, positions, quotes, ASSET_CLASS)
        holdings = []
        for p in decisions.held(positions, ASSET_CLASS):
            price = decisions.usable_price(quotes, p["symbol"], ASSET_CLASS)
            worth = p["cost_basis"] if price is None else p["quantity"] * price
            share = "0" if value <= 0 else format((worth * 100 / value).quantize(CENT, ROUND_HALF_UP), "f")
            shown = "no data (valued at cost)" if price is None else "$" + format(price, ",")
            holdings.append(
                f"- {p['symbol']}: quantity {_number(p['quantity'])}, average cost {_unit_usd(p['average_cost'])},"
                f" price {shown}, value {_usd(worth)}, {share}% of portfolio value,"
                f" stop {_unit_usd(p['average_cost'] * (1 - STOP))}"
            )
        prices = []
        history = []
        for symbol in self.symbols:
            price = decisions.usable_price(quotes, symbol, ASSET_CLASS)
            prices.append(f"- {symbol}: {'no data' if price is None else '$' + format(price, ',')}")
            rows = sorted(bars.get(symbol, []), key=lambda bar: bar.day)
            if not rows:
                history.append(f"{symbol}: no data")
                continue
            history.append(f"{symbol} (date open high low close):")
            history += [f"  {b.day.isoformat()} {_number(b.open)} {_number(b.high)} {_number(b.low)}"
                        f" {_number(b.close)}" for b in rows]
        return fill(self.prompt_template, {
            "decision_time": _time(at),
            "starting_cash": _usd(starting_cash),
            "cash": _usd(cash),
            "portfolio_value": _usd(value),
            "holdings": "\n".join(holdings) or "None: all cash.",
            "prices": "\n".join(prices),
            "history": "\n".join(history),
            "symbols": ", ".join(self.symbols),
            "max_position": _percent(LARGEST_POSITION),
            "min_cash": _percent(MIN_CASH),
            "stop": _percent(STOP),
            "slippage_bps": _number(self.slippage_bps),
            "slippage_percent": _percent(Decimal(self.slippage_bps) / 10000),
            "stop_minutes": _number(STOP_MINUTES),
            "decide_hours": _number(DECIDE_MINUTES // 60),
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
