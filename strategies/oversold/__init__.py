"""Oversold: buy the most oversold S&P 500 stocks, sell on recovery, a stop or time (PLAN section 4).

`scan` (Mondays 09:45 New York, or the week's first trading day) ranks the
stocks whose 21-day Williams %R on the last close is below -80, most oversold
first, and fills free slots (5 positions at most, 20% of starting cash each).
`exits` (every trading day 15:45, 12:45 on a 13:00 close) sells a holding at
10% under its average cost, when %R is above -20, or after 20 trading days.
`stops` (every 30 minutes in market hours) applies the 10% stop only. Nothing is
kept in state: every run works from the ledger. See docs/OVERSOLD.md.
"""
from datetime import datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal

from engine import decisions
from engine.schedule import market_days, market_interval, weekly
from engine.strategy import Order, Strategy
from marketdata.calendar import NEW_YORK
from marketdata.universe import load_universe
from strategies.oversold import indicators
from strategies.oversold.quality import default_filter

UNIVERSE = "sp500"
PERIOD = 21
ENTRY_BELOW = Decimal(-80)
EXIT_ABOVE = Decimal(-20)
STOP = Decimal("0.10")  # below average cost
MAX_HOLD_DAYS = 20  # trading days
MAX_POSITIONS = 5
POSITION = Decimal("0.20")  # of starting cash
SCAN_AT = time(9, 45)  # New York
EXIT_AT = time(15, 45)  # New York
STOP_MINUTES = 30
BAR_DAYS = 120  # calendar days of daily bars
ASSET_CLASS = "stock"
CENT = Decimal("0.01")


class Oversold(Strategy):
    id = "oversold"
    schedules = (weekly("scan", SCAN_AT), market_days("exits", EXIT_AT), market_interval("stops", STOP_MINUTES))

    def __init__(self, quality=None):
        """`quality(symbols, context)` -> {symbol: QualityResult}; default: the Buffett filter on SEC data."""
        self.quality = default_filter() if quality is None else quality
        self.symbols = tuple(load_universe(UNIVERSE))

    def run(self, context):
        if context.schedule == "scan":
            return self.scan(context)
        if context.schedule == "exits":
            return self.exits(context)
        if context.schedule == "stops":
            return self.stops(context)
        raise ValueError(f"unknown schedule {context.schedule!r}")

    @staticmethod
    def dates(context):
        """(run date, last session): New York dates of the slot (or the clock) and the trading day before."""
        at = context.slot_at if context.slot_at is not None else context.clock()
        run_date = at.astimezone(NEW_YORK).date()
        calendar = context.market_data.calendar
        last = run_date - timedelta(days=1)
        while not calendar.is_trading_day(last):
            last -= timedelta(days=1)
        return run_date, last

    @staticmethod
    def analyses(context, symbols, run_date, last_session):
        """{symbol: Analysis or skip reason} from one daily_bars call, completed sessions only."""
        bars = context.market_data.daily_bars(list(symbols), ASSET_CLASS, run_date - timedelta(days=BAR_DAYS),
                                              run_date - timedelta(days=1))
        result = {}
        for symbol in symbols:
            if symbol not in bars:
                result[symbol] = "no_data"
                continue
            rows = sorted((b for b in bars[symbol] if b.day < run_date), key=lambda b: b.day)
            if not rows or rows[-1].day != last_session:
                result[symbol] = "no_recent_bar"
                continue
            result[symbol] = indicators.analyze(rows, PERIOD)
        return result

    @staticmethod
    def fresh(context, symbols):
        """(quotes, fresh symbols) from one latest_quotes call."""
        account = context.account
        quotes = context.market_data.latest_quotes(list(symbols), ASSET_CLASS)
        fresh = decisions.fresh_symbols(quotes, list(symbols), ASSET_CLASS, context.clock(),
                                        account.stale_quote_seconds(ASSET_CLASS))
        return quotes, set(fresh)

    def scan(self, context):
        account = context.account
        run_date, last_session = self.dates(context)
        held = {p["symbol"] for p in decisions.held(account.positions(), ASSET_CLASS)}
        counts = {}
        candidates = []
        for symbol, analysis in self.analyses(context, self.symbols, run_date, last_session).items():
            if isinstance(analysis, str):
                reason = analysis
            elif analysis.williams_r < ENTRY_BELOW:
                candidates.append((symbol, analysis))
                continue
            else:
                reason = "not_oversold"
            counts[reason] = counts.get(reason, 0) + 1
        candidates.sort(key=lambda c: (c[1].williams_r, c[0]))

        free_slots = MAX_POSITIONS - len(held)
        size = (account.starting_cash() * POSITION).quantize(CENT, ROUND_DOWN)
        cash = account.cash()
        others = [symbol for symbol, _a in candidates if symbol not in held]
        checks = self.quality(others, context) if others else {}
        fresh = self.fresh(context, others)[1] if others else set()

        slots_left, cash_left = free_slots, cash
        orders = []
        rows = []
        for rank, (symbol, analysis) in enumerate(candidates, 1):
            check = None if symbol in held else checks[symbol]
            if check is None:
                outcome = "already_held"
            elif not check.passed:
                outcome = "quality_failed"
            elif slots_left <= 0:
                outcome = "no_free_slot"
            elif cash_left < size:
                outcome = "not_enough_cash"
            elif symbol not in fresh:
                outcome = "no_fresh_quote"
            else:
                outcome = "buy"
                slots_left -= 1
                cash_left -= size
                orders.append(Order(symbol, ASSET_CLASS, "buy", notional=size))
            rows.append({
                "rank": rank, "symbol": symbol, "williams_r": analysis.williams_r,
                "williams_r_ema": analysis.williams_r_ema, "trend_confirmed": analysis.trend_confirmed,
                "close": analysis.close,
                "quality": None if check is None else {"passed": check.passed, "detail": check.detail},
                "outcome": outcome,
            })
        context.report({
            "kind": "scan", "run_date": run_date.isoformat(), "last_session": last_session.isoformat(),
            "universe": len(self.symbols), "free_slots": free_slots, "cash": cash, "position_size": size,
            "counts": counts, "candidates": rows,
        })
        return orders

    def exits(self, context):
        account = context.account
        run_date, last_session = self.dates(context)
        mine = decisions.held(account.positions(), ASSET_CLASS)
        holdings = []
        orders = []
        if mine:
            symbols = [p["symbol"] for p in mine]
            analyses = self.analyses(context, symbols, run_date, last_session)
            quotes, fresh = self.fresh(context, symbols)
            entries = self.entry_dates(account)
            calendar = context.market_data.calendar
            for p in mine:
                symbol = p["symbol"]
                analysis = analyses[symbol]
                price = quotes[symbol].price if symbol in fresh else None
                wr = None if isinstance(analysis, str) else analysis.williams_r
                days = trading_days_after(calendar, entries[symbol], run_date)
                if price is not None and price <= p["average_cost"] * (1 - STOP):
                    reason = "stop"
                elif wr is not None and wr > EXIT_ABOVE:
                    reason = "recovered"
                elif days >= MAX_HOLD_DAYS:
                    reason = "time"
                else:
                    reason = None
                if reason is not None:
                    orders.append(Order(symbol, ASSET_CLASS, "sell", quantity=p["quantity"]))
                holdings.append({
                    "symbol": symbol, "quantity": p["quantity"], "average_cost": p["average_cost"],
                    "price": price, "williams_r": wr, "skip": analysis if isinstance(analysis, str) else None,
                    "trading_days_held": days, "outcome": "hold" if reason is None else "sell",
                    "reason": reason,
                })
        context.report({"kind": "exits", "run_date": run_date.isoformat(),
                        "last_session": last_session.isoformat(), "holdings": holdings})
        return orders

    def stops(self, context):
        mine = decisions.held(context.account.positions(), ASSET_CLASS)
        if not mine:
            return []
        quotes, fresh = self.fresh(context, [p["symbol"] for p in mine])
        return [Order(p["symbol"], ASSET_CLASS, "sell", quantity=p["quantity"]) for p in mine
                if p["symbol"] in fresh and quotes[p["symbol"]].price <= p["average_cost"] * (1 - STOP)]

    @staticmethod
    def entry_dates(account):
        """{symbol: New York date of its latest stock buy fill}."""
        result = {}
        for f in account.fills():  # by id: a later buy replaces an earlier one
            if f["asset_class"] == ASSET_CLASS and f["side"] == "buy":
                result[f["symbol"]] = datetime.fromisoformat(f["filled_at"]).astimezone(NEW_YORK).date()
        return result


def trading_days_after(calendar, day, end):
    """Trading days after `day` up to and including `end`."""
    count = 0
    d = day + timedelta(days=1)
    while d <= end:
        if calendar.is_trading_day(d):
            count += 1
        d += timedelta(days=1)
    return count

