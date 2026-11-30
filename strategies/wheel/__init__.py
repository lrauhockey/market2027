"""Wheel: cash-secured puts, then covered calls, on model-picked large caps (PLAN section 4).

`open` (Mondays 09:40 New York, or the week's first trading day) starts at most
one new cycle when fewer than 5 are open: the `picker` slot picks a stock priced
$20 to $150 and the strategy sells a put about 10% below its price, about 14
days out, sized floor(slot / (strike x 100)). `checks` (every 5 minutes in
market hours) buys an option back at 50% of its premium, sells a new put after
a close or a worthless expiry, and sells covered calls 10% above the assigned
cost until the shares are called away. Settlement is the runner's, before each
real run. The only state is `cycles`; everything else is read from the ledger.
See docs/AI-DECISIONS.md "Wheel strategy" and docs/OPTIONS.md.
"""
from datetime import UTC, time, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal
from pathlib import Path

from engine import decisions
from engine.options import (
    MULTIPLIER,
    STRIKE_STEP,
    collateral_cents,
    is_due,
    parse_contract,
    usable_option_quote,
)
from engine.schedule import market_interval, weekly
from engine.strategy import Order, Strategy
from llm.errors import InvalidReplyError
from marketdata.base import MarketDataError
from marketdata.calendar import NEW_YORK
from marketdata.universe import load_universe
from strategies.prompt_text import CENT, fill, new_york_time, number, percent, usd

HERE = Path(__file__).resolve().parent
SLOTS = 5
SLOT = Decimal("0.20")  # of starting cash, per cycle
PRICE_MIN = 20  # dollars, inclusive
PRICE_MAX = 150
PUT_BELOW = Decimal("0.10")  # put target strike: price x (1 - PUT_BELOW)
CALL_ABOVE = Decimal("0.10")  # call target strike: average cost x (1 + CALL_ABOVE)
TARGET_DAYS = 14
EXPIRY_WINDOW = (7, 21)  # calendar days from the run's New York date
STRIKE_BAND = Decimal("0.05")  # strikes within target x (1 +- STRIKE_BAND)
CLOSE_AT = Decimal("0.50")  # buy back when the ask costs this share of the premium or less
OPEN_AT = time(9, 40)  # New York
CHECK_MINUTES = 5
STOCK = "stock"
OPTION = "option"


class RefusedPick(ValueError):
    """The model's pick is not an eligible symbol; `complete_json` asks once more."""


class Wheel(Strategy):
    id = "wheel"
    slot = "picker"
    schedules = (weekly("open", OPEN_AT), market_interval("checks", CHECK_MINUTES))

    def __init__(self):
        self.symbols = tuple(load_universe("sp500"))
        self.system_template = (HERE / "system.txt").read_text()
        self.prompt_template = (HERE / "prompt.txt").read_text()

    def run(self, context):
        if context.schedule == "open":
            return self.open(context)
        if context.schedule == "checks":
            return self.checks(context)
        raise ValueError(f"unknown schedule {context.schedule!r}")

    @staticmethod
    def slot_size(starting_cash):
        """One cycle's cash, rounded down to cents: $20,000 of $100,000."""
        return (starting_cash * SLOT).quantize(CENT, ROUND_DOWN)

    # ---- open ----

    def open(self, context):
        cycles = reconcile(context)
        report = {"kind": "open", "outcome": None, "symbol": None, "contract": None, "contracts": None,
                  "orders": []}
        orders = self._open(context, cycles, report)
        context.report(report)
        return orders

    def _open(self, context, cycles, report):
        account = context.account
        if len(cycles) >= SLOTS:
            report["outcome"] = "no_free_slot"
            return []
        slot = self.slot_size(account.starting_cash())
        free = account.cash() - account.reserved_cash()
        quotes = context.market_data.latest_quotes(list(self.symbols), STOCK)
        fresh = decisions.fresh_symbols(quotes, self.symbols, STOCK, context.clock(),
                                        account.stale_quote_seconds(STOCK))
        eligible = [s for s in fresh if PRICE_MIN <= quotes[s].price <= PRICE_MAX and s not in cycles]
        if not eligible:
            report["outcome"] = "no_candidates"
            return []
        if context.llm is None:
            raise RuntimeError("no LLM client: the runner was built without llm")
        at = context.slot_at if context.slot_at is not None else context.clock()
        prompt = self.prompt(at, sorted(cycles), eligible, slot)
        refused = []  # (reply, reason), in the order validate saw them
        validate = _validator(set(self.symbols), set(cycles), set(eligible), refused)
        try:
            result = context.llm.complete_json(
                self.slot, fill(self.system_template, {}), prompt, validate,
                competitor_id=context.competitor_id, run_id=context.run_id,
            )
        except InvalidReplyError:
            result = None  # both replies refused: no new cycle this week
        for seq, (item, reason) in enumerate(refused):
            context.reject(seq, item, reason)
        if result is None:
            report["outcome"] = "no_pick"
            return []
        symbol = result.data["symbol"].strip().upper()
        report["symbol"] = symbol
        price = self._price_now(context, symbol)  # the model call may take minutes (case 029)
        if price is None:
            report["outcome"] = "no_price"
            return []
        found = _find(context, symbol, "put", price * (1 - PUT_BELOW), price)
        if found is None:
            report["outcome"] = "no_contract"
            return []
        contract_symbol, contract, _quote = found
        contracts = contract_count(slot, contract.strike)
        report["contract"], report["contracts"] = contract_symbol, contracts
        if contracts == 0 or Decimal(collateral_cents(contract, contracts)) / 100 > free:
            report["outcome"] = "insufficient_cash"
            return []
        cycles[symbol] = {"started_at": at.astimezone(UTC).isoformat(), "phase": "put"}
        context.state.set("cycles", cycles)
        report["outcome"] = "open_put"
        report["orders"] = [{"seq": 0, "symbol": contract_symbol, "reason": "open_put"}]
        return [Order(contract_symbol, OPTION, "sell", quantity=contracts)]

    @staticmethod
    def _price_now(context, symbol):
        """The pick's stock price fetched again after the model call, or None.

        None when the fetch fails, or the quote is unusable, stale at the clock read
        after the fetch, or outside $20 to $150.
        """
        try:
            quotes = context.market_data.latest_quotes([symbol], STOCK)
        except MarketDataError:
            return None
        if not decisions.fresh_symbols(quotes, [symbol], STOCK, context.clock(),
                                       context.account.stale_quote_seconds(STOCK)):
            return None
        price = quotes[symbol].price
        return price if PRICE_MIN <= price <= PRICE_MAX else None

    def prompt(self, at, in_cycle, eligible, slot):
        """The filled prompt: identical inputs give identical text."""
        return fill(self.prompt_template, {
            "decision_time": new_york_time(at),
            "in_cycle": ", ".join(in_cycle) or "none",
            "slots": number(SLOTS),
            "slot": usd(slot),
            "price_min": usd(PRICE_MIN),
            "price_max": usd(PRICE_MAX),
            "put_below": percent(PUT_BELOW),
            "target_days": number(TARGET_DAYS),
            "close_at": percent(CLOSE_AT),
            "call_above": percent(CALL_ABOVE),
            "symbols": ", ".join(eligible),
        })

    # ---- checks ----

    def checks(self, context):
        account = context.account
        cycles = reconcile(context)
        if not cycles:
            return []
        now = context.clock()
        slot = self.slot_size(account.starting_cash())
        free = account.cash() - account.reserved_cash()
        positions = account.positions()
        shares = {p["symbol"]: p for p in decisions.held(positions, STOCK)}
        options = _options_by_underlying(positions)
        calendar = context.market_data.calendar

        tradable = [p for u in sorted(cycles) for p, c in options.get(u, [])
                    if not _awaiting(calendar, c, now)]
        option_quotes = {}
        if tradable:
            try:
                option_quotes = context.market_data.latest_quotes([p["symbol"] for p in tradable], OPTION)
            except MarketDataError:
                option_quotes = None  # every open option is unchanged this run
        quoted_at = context.clock()  # judged after the fetch (case 029)
        need_price = [u for u in sorted(cycles) if u not in options and cycles[u]["phase"] == "put"]
        stock_quotes = {}
        if need_price:
            try:
                stock_quotes = context.market_data.latest_quotes(need_price, STOCK)
            except MarketDataError:
                stock_quotes = {}
        fresh = set(decisions.fresh_symbols(stock_quotes, need_price, STOCK, context.clock(),
                                            account.stale_quote_seconds(STOCK)))

        closes, sells, stock_sells = [], [], []  # (Order, reason)
        option_limit = timedelta(seconds=account.stale_quote_seconds(OPTION))
        for underlying in sorted(cycles):
            held = options.get(underlying)
            if held:
                for p, contract in held:
                    if _awaiting(calendar, contract, now) or option_quotes is None:
                        continue  # awaiting settlement, or no quotes this run
                    quote = option_quotes.get(p["symbol"])
                    if not usable_option_quote(quote, p["symbol"]):
                        continue
                    if quoted_at.astimezone(UTC) - quote.timestamp.astimezone(UTC) > option_limit:
                        continue
                    contracts = -p["quantity"]
                    premium = -p["cost_basis"]
                    if quote.ask * MULTIPLIER * contracts <= CLOSE_AT * premium:
                        closes.append((Order(p["symbol"], OPTION, "buy", quantity=contracts), "close_50"))
                continue
            phase = cycles[underlying]["phase"]
            if phase == "put":
                if underlying not in fresh:
                    continue  # no usable fresh price: try again next check
                price = stock_quotes[underlying].price
                found = _find(context, underlying, "put", price * (1 - PUT_BELOW), price)
                if found is None:
                    continue
                symbol, contract, _quote = found
                contracts = contract_count(slot, contract.strike)
                collateral = Decimal(collateral_cents(contract, contracts)) / 100
                if contracts == 0 or collateral > free:
                    continue  # no trade; the contract count is never shrunk
                free -= collateral
                sells.append((Order(symbol, OPTION, "sell", quantity=contracts), "sell_put"))
                continue
            stock = shares.get(underlying)
            if stock is None:
                continue
            if stock["quantity"] < MULTIPLIER:  # leftover shares after a split: sold, the cycle ends
                stock_sells.append((Order(underlying, STOCK, "sell", quantity=stock["quantity"]), "sell_leftover"))
                continue
            target = stock["average_cost"] * (1 + CALL_ABOVE)
            found = _find(context, underlying, "call", target, None)
            if found is None:
                continue
            symbol, contract, _quote = found
            contracts = (stock["quantity"] / MULTIPLIER).to_integral_value(ROUND_FLOOR)
            sells.append((Order(symbol, OPTION, "sell", quantity=contracts), "sell_call"))

        ordered = closes + sells + stock_sells
        if ordered:
            context.report({"kind": "checks", "orders": [
                {"seq": seq, "symbol": order.symbol, "reason": reason}
                for seq, (order, reason) in enumerate(ordered)]})
        return [order for order, _reason in ordered]


def reconcile(context):
    """The cycles state after reading the ledger: saved, and returned.

    A cycle holding stock of its underlying is in phase `call`. A `call` cycle with
    neither shares nor an option on its underlying was called away and is dropped.
    """
    cycles = context.state.get("cycles", {})
    positions = context.account.positions()
    stocks = {p["symbol"] for p in decisions.held(positions, STOCK)}
    options = _options_by_underlying(positions)
    for underlying in list(cycles):
        if underlying in stocks:
            cycles[underlying] = {**cycles[underlying], "phase": "call"}
        elif cycles[underlying]["phase"] == "call" and underlying not in options:
            del cycles[underlying]
    context.state.set("cycles", cycles)
    return cycles


def contract_count(slot, strike):
    """floor(slot / (strike x 100)) contracts."""
    return int((slot / (strike * MULTIPLIER)).to_integral_value(ROUND_FLOOR))


def _options_by_underlying(positions):
    """{underlying: [(position, Contract)]} of the open options."""
    result = {}
    for p in decisions.held(positions, OPTION):
        contract = parse_contract(p["symbol"])
        if contract is not None:
            result.setdefault(contract.underlying, []).append((p, contract))
    return result


def _awaiting(calendar, contract, now):
    """An open option past its expiry: it waits for the runner's settlement."""
    return contract.expiry < now.astimezone(NEW_YORK).date() or is_due(calendar, contract, now)


def _find(context, underlying, kind, target, price):
    """find_contract, with a MarketDataError from the chain read as no contract this run."""
    try:
        return find_contract(context, underlying, kind, target, price)
    except MarketDataError:
        return None


def find_contract(context, underlying, kind, target, price):
    """Fetch the chain around `target` and select a contract; (symbol, Contract, Quote) or None."""
    today = context.clock().astimezone(NEW_YORK).date()
    low = (target * (1 - STRIKE_BAND)).quantize(STRIKE_STEP, ROUND_CEILING)
    high = (target * (1 + STRIKE_BAND)).quantize(STRIKE_STEP, ROUND_FLOOR)
    chain = context.market_data.option_chain(
        underlying, kind, today + timedelta(days=EXPIRY_WINDOW[0]), today + timedelta(days=EXPIRY_WINDOW[1]),
        low, high)
    return select_contract(chain, underlying=underlying, kind=kind, target=target, price=price, today=today,
                           calendar=context.market_data.calendar, now=context.clock(),
                           stale_seconds=context.account.stale_quote_seconds(OPTION))


def select_contract(chain, *, underlying, kind, target, price, today, calendar, now, stale_seconds):
    """The contract to sell from `chain` ({symbol: Quote}), as (symbol, Contract, Quote), or None.

    Kept: a standard contract (root = underlying) of `kind`, expiring on a trading
    day 7 to 21 days after `today` (a day outside the calendar's years is
    excluded), strike within target x (1 +- 0.05), a usable quote no older than
    `stale_seconds` at `now` with a bid above 0, and for a put a strike below
    `price`. Chosen by (|days - 14|, days, |strike - target|), then the lower
    strike for a put and the higher for a call.
    """
    limit = timedelta(seconds=stale_seconds)
    low, high = target * (1 - STRIKE_BAND), target * (1 + STRIKE_BAND)
    best = None
    for symbol, quote in chain.items():
        contract = parse_contract(symbol)
        if contract is None or contract.underlying != underlying or contract.kind != kind:
            continue
        days = (contract.expiry - today).days
        if not EXPIRY_WINDOW[0] <= days <= EXPIRY_WINDOW[1] or not low <= contract.strike <= high:
            continue
        try:
            if not calendar.is_trading_day(contract.expiry):
                continue
        except ValueError:  # outside the calendar's years: never opened, it could not settle
            continue
        if not usable_option_quote(quote, symbol):
            continue
        if now.astimezone(UTC) - quote.timestamp.astimezone(UTC) > limit:
            continue
        if kind == "put" and not contract.strike < price:
            continue
        tie = contract.strike if kind == "put" else -contract.strike
        key = (abs(days - TARGET_DAYS), days, abs(contract.strike - target), tie)
        if best is None or key < best[0]:
            best = (key, (symbol, contract, quote))
    return None if best is None else best[1]


def _validator(symbols, in_cycle, eligible, refused):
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
            elif symbol in in_cycle:
                reason = "already_in_cycle"
            else:
                reason = "not_eligible"
        refused.append((data, reason))
        raise RefusedPick(f"pick refused: {reason}")
    return validate
