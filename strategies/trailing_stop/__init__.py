"""Trailing stop: a model-picked stock each week, managed by a fixed ladder (PLAN section 4).

`pick` (Mondays 09:35 New York, or the week's first trading day) asks the
`picker` slot for one symbol when fewer than 3 stocks are held and buys 20% of
starting cash. `checks` (every 5 minutes in market hours) runs `rules.check` on
each holding: adds at -20% and -15%, exits at -25% and -10%, and a 5% trail from
+10%. A checks run that orders reports each order's rule reason (`Step.reason`).
Orders are matched to their outcome at the next run through the runner's
order key. See docs/AI-DECISIONS.md.
"""
from datetime import time
from decimal import ROUND_DOWN, ROUND_FLOOR, Decimal
from pathlib import Path

from engine import decisions
from engine.schedule import market_interval, weekly
from engine.strategy import Order, Strategy
from llm.errors import InvalidReplyError
from marketdata.universe import load_universe
from strategies.prompt_text import CENT, fill, new_york_time, number, percent, usd
from strategies.trailing_stop import rules

HERE = Path(__file__).resolve().parent
ASSET_CLASS = "stock"
INITIAL = Decimal("0.20")  # of starting cash
ADD_15 = Decimal("0.05")  # of starting cash
ADD_20 = Decimal("0.08")  # of starting cash
MAX_POSITIONS = 3
PICK_AT = time(9, 35)  # New York
CHECK_MINUTES = 5
ADD_FLAGS = {"add_15": "added_15", "add_20": "added_20"}  # pending kind -> ladder flag


class RefusedPick(ValueError):
    """The model's pick is not an eligible symbol; `complete_json` asks once more."""


class TrailingStop(Strategy):
    id = "trailing-stop"
    slot = "picker"
    schedules = (weekly("pick", PICK_AT), market_interval("checks", CHECK_MINUTES))

    def __init__(self):
        # S&P 500 first, then the small and mid caps, in file order, duplicates removed.
        self.symbols = tuple(dict.fromkeys([*load_universe("sp500"), *load_universe("small_mid")]))
        self.system_template = (HERE / "system.txt").read_text()
        self.prompt_template = (HERE / "prompt.txt").read_text()

    def run(self, context):
        if context.schedule == "pick":
            return self.pick(context)
        if context.schedule == "checks":
            return self.checks(context)
        raise ValueError(f"unknown schedule {context.schedule!r}")

    @staticmethod
    def sizes(starting_cash):
        """(initial, add_15, add_20) in dollars, rounded down to cents."""
        return tuple((starting_cash * f).quantize(CENT, ROUND_DOWN) for f in (INITIAL, ADD_15, ADD_20))

    def reconcile(self, context):
        """See `reconcile`."""
        return reconcile(context)

    def pick(self, context):
        account = context.account
        _ladders, mine = self.reconcile(context)
        if len(mine) >= MAX_POSITIONS:
            return []
        initial, add_15, add_20 = self.sizes(account.starting_cash())
        if account.cash() < initial:
            return []
        held = [p["symbol"] for p in mine]
        quotes = context.market_data.latest_quotes(list(self.symbols), ASSET_CLASS)
        fresh = decisions.fresh_symbols(quotes, self.symbols, ASSET_CLASS, context.clock(),
                                        account.stale_quote_seconds(ASSET_CLASS))
        eligible = [s for s in fresh if s not in held]
        if not eligible:
            return []
        if context.llm is None:
            raise RuntimeError("no LLM client: the runner was built without llm")
        at = context.slot_at if context.slot_at is not None else context.clock()
        prompt = self.prompt(at, held, eligible, initial, add_15, add_20)
        refused = []  # (reply, reason), in the order validate saw them
        validate = _validator(set(self.symbols), set(held), set(eligible), refused)
        try:
            result = context.llm.complete_json(
                self.slot, fill(self.system_template, {}), prompt, validate,
                competitor_id=context.competitor_id, run_id=context.run_id,
            )
        except InvalidReplyError:
            result = None  # both replies refused: skip the week
        for seq, (item, reason) in enumerate(refused):
            context.reject(seq, item, reason)
        if result is None:
            return []
        symbol = result.data["symbol"].strip().upper()
        context.state.set("pending", [
            {"order_key": f"{context.competitor_id}:{context.run_id}:0", "symbol": symbol, "kind": "entry"}])
        return [Order(symbol, ASSET_CLASS, "buy", notional=initial)]

    def prompt(self, at, held, eligible, initial, add_15, add_20):
        """The filled prompt: identical inputs give identical text."""
        return fill(self.prompt_template, {
            "decision_time": new_york_time(at),
            "held": ", ".join(held) or "none",
            "initial": usd(initial),
            "max_positions": number(MAX_POSITIONS),
            "check_minutes": number(CHECK_MINUTES),
            "hard_exit": percent(rules.HARD_EXIT),
            "add_20_at": percent(rules.ADD_20_AT),
            "add_20": usd(add_20),
            "add_15_at": percent(rules.ADD_15_AT),
            "add_15": usd(add_15),
            "stop_loss": percent(rules.STOP_LOSS),
            "trail_start": percent(rules.TRAIL_START),
            "trail_gap": percent(rules.TRAIL_GAP),
            "symbols": ", ".join(eligible),
        })

    def checks(self, context):
        ladders, mine = self.reconcile(context)
        if not mine:
            return []
        _initial, add_15, add_20 = self.sizes(context.account.starting_cash())
        return ladder_checks(context, ladders, mine, add_15, add_20)


def reconcile(context):
    """Apply filled pending orders, drop ladders no longer held, adopt unmanaged holdings.

    Returns (ladders, held stock positions). Saves both state keys, `pending` cleared.
    Shared with the congress mirror, which keeps the same two keys in its own state.
    """
    account = context.account
    ladders = context.state.get("ladders", {})
    pending = context.state.get("pending", [])
    if pending:
        orders = {o["order_key"]: o for o in account.orders()}
        prices = {f["order_id"]: f["price"] for f in account.fills()}
        for item in pending:
            order = orders.get(item["order_key"])
            if (order is None or order["status"] != "filled" or order["asset_class"] != ASSET_CLASS
                    or order["side"] != "buy" or order["symbol"] != item["symbol"]):
                continue
            symbol = item["symbol"]
            if item["kind"] == "entry":
                ladders[symbol] = _ladder(prices[order["id"]])
            elif item["kind"] in ADD_FLAGS and symbol in ladders:
                ladders[symbol][ADD_FLAGS[item["kind"]]] = True
    mine = decisions.held(account.positions(), ASSET_CLASS)
    ladders = {p["symbol"]: ladders.get(p["symbol"]) or _ladder(p["average_cost"]) for p in mine}
    context.state.set("ladders", ladders)
    context.state.set("pending", [])
    return ladders, mine


def ladder_checks(context, ladders, mine, add_15, add_20, closing=()):
    """The checks loop over the held stocks `mine` (non-empty, after `reconcile`).

    One `latest_quotes` call; `rules.check` on each holding with a fresh usable quote.
    A symbol in `closing` (the congress mirror's disclosed sales) is sold whole
    instead, with reason `disclosed_sale`. Saves `ladders` and `pending`, reports
    the orders' reasons, returns the orders: sells first, then buys.
    """
    account = context.account
    quotes = context.market_data.latest_quotes([p["symbol"] for p in mine], ASSET_CLASS)
    fresh = set(decisions.fresh_symbols(quotes, [p["symbol"] for p in mine], ASSET_CLASS,
                                        context.clock(), account.stale_quote_seconds(ASSET_CLASS)))
    slip = Decimal(account.slippage_bps(ASSET_CLASS)) / 10000
    cash = account.cash()
    sells = []  # (Order, reason)
    buys = []  # (Order, kind)
    for p in sorted(mine, key=lambda p: p["symbol"]):
        symbol = p["symbol"]
        if symbol not in fresh:
            continue  # no usable fresh price: unchanged, checked again next time
        if symbol in closing:
            sells.append((Order(symbol, ASSET_CLASS, "sell", quantity=p["quantity"]), "disclosed_sale"))
            continue
        price = quotes[symbol].price
        step = rules.check(rules.Ladder(**ladders[symbol]), price, add_15=add_15, add_20=add_20)
        if step.action == "add":
            shares = (step.notional / (price * (1 + slip))).to_integral_value(ROUND_FLOOR)
            if cash < step.notional or shares < 1:
                continue  # not placed and not done: holds, evaluated again next check
            cash -= step.notional
            buys.append((Order(symbol, ASSET_CLASS, "buy", notional=step.notional), step.reason))
        elif step.action == "sell_all":
            sells.append((Order(symbol, ASSET_CLASS, "sell", quantity=p["quantity"]), step.reason))
        ladders[symbol] = {**ladders[symbol], "trailing": step.ladder.trailing, "high": step.ladder.high}
    context.state.set("ladders", ladders)
    context.state.set("pending", [
        {"order_key": f"{context.competitor_id}:{context.run_id}:{len(sells) + i}", "symbol": order.symbol,
         "kind": kind}
        for i, (order, kind) in enumerate(buys)])
    ordered = sells + buys
    if ordered:
        context.report({"kind": "checks", "orders": [
            {"seq": seq, "symbol": order.symbol, "reason": reason} for seq, (order, reason) in enumerate(ordered)]})
    return [order for order, _reason in ordered]


def _ladder(entry_price):
    return {"entry_price": entry_price, "added_15": False, "added_20": False, "trailing": False, "high": None}


def _validator(symbols, held, eligible, refused):
    """The `validate` callback: accepts only {"symbol": <eligible symbol>}; records each refusal."""
    def validate(data):
        symbol = data.get("symbol") if isinstance(data, dict) else None
        if not isinstance(symbol, str):
            reason = "invalid_pick"
        else:
            symbol = symbol.strip().upper()
            if symbol in eligible:
                return
            if symbol not in symbols:
                reason = "unknown_symbol"
            elif symbol in held:
                reason = "already_held"
            else:
                reason = "no_data"
        refused.append((data, reason))
        raise RefusedPick(f"pick refused: {reason}")
    return validate
