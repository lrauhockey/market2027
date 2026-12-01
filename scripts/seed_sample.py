"""Write a sample season with 28 days of trades, runs, snapshots and model calls, to look at the pages.

Run from the repo root:
  venv/bin/python scripts/seed_sample.py [--dir DIR]
DIR must not exist (default: a new temporary directory). It gets sample-season.toml
and sample.db, written only through the engine (runner, ledger, valuer, usage store)
with the fake strategies and market data below: no network, no keys, no .env value.
It prints both paths and the app command that shows them. See docs/LEADERBOARD.md.
"""
import argparse
import dataclasses
import json
import logging
import shlex
import shutil
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.ledger import CRYPTO_STEP
from engine.registry import build_registry
from engine.runner import Runner
from engine.schedule import every_day, market_days, market_interval, slots, weekly
from engine.season import init_season, load_season, season_toml
from engine.strategy import Order, Strategy
from engine.valuation import Valuer, valuation_slots
from llm.usage import UsageStore
from marketdata.base import Bar, Quote
from marketdata.calendar import NEW_YORK, MarketCalendar

REAL_FILE = ROOT / "config" / "season.toml"
DAYS_BACK = 28
SEASON_FILE = "sample-season.toml"
DB_FILE = "sample.db"
LATE = timedelta(minutes=20)  # past the 15-minute rule: recorded missed
CENT = Decimal("0.01")
POSITION = Decimal("20000.00")  # the oversold buy size

# Price = base x (100 + trend x day + wiggle[day % 7]) / 100, day = calendar days since the start.
PRICES = {
    "SPY": ("500", "0.15"), "AAPL": ("200", "0.6"), "MSFT": ("400", "-0.5"), "NVDA": ("120", "0.8"),
    "XOM": ("110", "-0.2"), "KO": ("60", "-2"), "PG": ("160", "0.2"), "PFE": ("28", "0.9"),
    "LLY": ("800", "-1.2"), "MRK": ("100", "0.1"), "BTC/USD": ("60000", "0.7"), "ETH/USD": ("3000", "-0.9"),
}
WIGGLE = ("0", "0.4", "-0.3", "0.6", "-0.5", "0.2", "-0.1")
MODELS = {  # competitor id -> (slot, provider, cost per call or None when unpriced)
    "ai-claude-stocks": ("claude", "anthropic", "0.01245"),
    "ai-openai-stocks": ("openai", "openai", None),
    "ai-nemotron-stocks": ("nemotron", "openrouter", "0.00005"),
    "ai-claude-crypto": ("claude", "anthropic", "0.01180"),
    "ai-openai-crypto": ("openai", "openai", "0.00930"),
    "ai-nemotron-crypto": ("nemotron", "openrouter", "0.00006"),
    "trailing-stop": ("picker", "anthropic", "0.00410"),
}


class Refused(Exception):
    """The sample season cannot be made for this `now`; nothing was written."""


def asset_class(symbol):
    return "crypto" if "/" in symbol else "stock"


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class SampleMarket:
    """Fixed made-up prices by New York date; quotes stamped with the clock (always fresh)."""

    def __init__(self, first_day, clock):
        self.calendar = MarketCalendar()
        self.first_day = first_day
        self.clock = clock
        self.missing = set()  # (UTC time, symbol): no quote at that clock time

    def price(self, symbol, day):
        base, trend = PRICES[symbol]
        n = (day - self.first_day).days
        factor = 100 + Decimal(trend) * n + Decimal(WIGGLE[n % len(WIGGLE)])
        return (Decimal(base) * factor / 100).quantize(CENT, ROUND_HALF_UP)

    def latest_quotes(self, symbols, asset_class_):
        now = self.clock()
        day = now.astimezone(NEW_YORK).date()
        return {s: Quote(s, asset_class_, self.price(s, day), None, None, now, "sample")
                for s in symbols
                if s in PRICES and asset_class(s) == asset_class_ and (now.astimezone(UTC), s) not in self.missing}

    def daily_bars(self, symbols, asset_class_, start, end):
        result = {}
        for s in symbols:
            if s not in PRICES or asset_class(s) != asset_class_:
                continue
            rows, day = [], start
            while day <= end:
                if asset_class_ == "crypto" or self.calendar.is_trading_day(day):
                    p = self.price(s, day)
                    rows.append(Bar(day, p, p, p, p, Decimal(1000000)))
                day += timedelta(days=1)
            if rows:
                result[s] = rows
        return result


class SampleStrategy(Strategy):
    """Runs the planned action of each slot: {(schedule, slot_at UTC or None for manual): action}."""

    def __init__(self, competitor_id, schedules):
        self.id = competitor_id
        self.schedules = schedules
        self.plan = {}

    def run(self, context):
        slot = None if context.slot_at is None else context.slot_at.astimezone(UTC)
        return self.plan[(context.schedule, slot)](context)


def _sell_quantity(context, symbol, fraction):
    held = next(p["quantity"] for p in context.account.positions() if p["symbol"] == symbol)
    step = CRYPTO_STEP if asset_class(symbol) == "crypto" else Decimal(1)
    return (held * Decimal(fraction)).quantize(step, ROUND_DOWN)


def _orders(context, trades):
    """(Orders, reply items) for [(action, symbol, usd for a buy or fraction held for a sell, reason)]."""
    orders, items = [], []
    for action, symbol, amount, reason in trades:
        if action == "buy":
            orders.append(Order(symbol, asset_class(symbol), "buy", notional=Decimal(amount)))
            items.append({"symbol": symbol, "action": "buy", "usd": amount, "reason": reason})
        else:
            quantity = _sell_quantity(context, symbol, amount)
            orders.append(Order(symbol, asset_class(symbol), "sell", quantity=quantity))
            items.append({"symbol": symbol, "action": "sell", "quantity": str(quantity), "reason": reason})
    return orders, items


def _record(usage, context, attempt, outcome, reply, error=None):
    slot, provider, cost = MODELS[context.competitor_id]
    usage.record(
        competitor_id=context.competitor_id, run_id=str(context.run_id), slot=slot, provider=provider,
        model="sample-model", used_backup=False, attempt=attempt, outcome=outcome, error=error,
        input_tokens=1800 + 37 * context.run_id, output_tokens=0 if reply is None else 240 + 11 * context.run_id,
        latency_ms=1500, cost_usd=None if cost is None else Decimal(cost), system_prompt="(sample system prompt)",
        prompt="(sample prompt)", reply=reply,
    )


def decide(usage, trades, failed_first=False):
    """An AI decide run: its model calls (a failed attempt first, when asked), then its orders."""
    def action(context):
        orders, items = _orders(context, trades)
        attempt = 1
        if failed_first:
            _record(usage, context, 1, "provider_error", None, "provider_error: HTTP 503 (sample)")
            attempt = 2
        _record(usage, context, attempt, "ok", json.dumps({"trades": items, "commentary": "Sample decision."}))
        return orders
    return action


def pick(usage, symbol, usd, reason):
    """A trailing-stop pick: one model call with the reply's reason, one buy."""
    def action(context):
        _record(usage, context, 1, "ok", json.dumps({"symbol": symbol, "reason": reason}))
        return [Order(symbol, "stock", "buy", notional=Decimal(usd))]
    return action


def sell_on_report(report, symbol):
    """A run that stores `report` (unless None) and sells all of `symbol`."""
    def action(context):
        if report is not None:
            context.report(report(context) if callable(report) else report)
        return [Order(symbol, asset_class(symbol), "sell", quantity=_sell_quantity(context, symbol, 1))]
    return action


def scan(market, calendar, candidates):
    """An oversold scan run: its report from the account, buys of its `buy` candidates."""
    def action(context):
        account = context.account
        run_date = context.slot_at.astimezone(NEW_YORK).date()
        last = _previous_session(calendar, run_date)
        held = {p["symbol"] for p in account.positions()}
        rows = []
        for rank, (symbol, wr, outcome, score) in enumerate(candidates, 1):
            rows.append({
                "rank": rank, "symbol": symbol, "williams_r": Decimal(wr), "williams_r_ema": Decimal(wr) + 4,
                "trend_confirmed": rank == 1, "close": market.price(symbol, last),
                "quality": None if symbol in held else {
                    "passed": outcome == "buy", "detail": {"score": score, "unknown": 0, "reason": None}},
                "outcome": "already_held" if symbol in held else outcome,
            })
        context.report({
            "kind": "scan", "run_date": run_date.isoformat(), "last_session": last.isoformat(),
            "universe": 503, "free_slots": 5 - len(held), "cash": account.cash(), "position_size": POSITION,
            "counts": {"no_data": 2, "not_oversold": 501 - len(candidates)}, "candidates": rows,
        })
        return [Order(r["symbol"], "stock", "buy", notional=POSITION) for r in rows if r["outcome"] == "buy"]
    return action


def exits_report(market, calendar, sell, reason):
    """The oversold exits report: `sell` sold for `reason`, every other holding held."""
    def report(context):
        run_date = context.slot_at.astimezone(NEW_YORK).date()
        holdings = [{
            "symbol": p["symbol"], "quantity": p["quantity"], "average_cost": p["average_cost"],
            "price": market.price(p["symbol"], run_date),
            "williams_r": Decimal("-12.5") if p["symbol"] == sell else Decimal("-70.25"), "skip": None,
            "trading_days_held": 6, "outcome": "sell" if p["symbol"] == sell else "hold",
            "reason": reason if p["symbol"] == sell else None,
        } for p in context.account.positions()]
        return {"kind": "exits", "run_date": run_date.isoformat(),
                "last_session": _previous_session(calendar, run_date).isoformat(), "holdings": holdings}
    return report


def fail(message):
    def action(_context):
        raise RuntimeError(message)
    return action


def _previous_session(calendar, day):
    day -= timedelta(days=1)
    while not calendar.is_trading_day(day):
        day -= timedelta(days=1)
    return day


def sample_season(now):
    """The sample season for `now`. Raises Refused when `now` is not before the real season's end."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    real = load_season(REAL_FILE)
    # Compare in UTC: New York datetimes compare by wall time around the fall back.
    if now.astimezone(UTC) >= real.end.astimezone(UTC):
        raise Refused(f"the real season ends {real.end:%Y-%m-%d %H:%M} ET: no sample season from then on")
    first = now.astimezone(NEW_YORK).date() - timedelta(days=DAYS_BACK)
    return dataclasses.replace(real, name="sample", start=datetime.combine(first, time(9, 30), tzinfo=NEW_YORK))


def _day_slot(schedule, calendar, day, wall):
    """The first slot of `schedule` on `day` at or after the New York wall time."""
    start = datetime.combine(day, wall, tzinfo=NEW_YORK)
    return slots(schedule, calendar, start, datetime.combine(day + timedelta(days=1), time(0), tzinfo=NEW_YORK))[0]


def _fill(directory, season, now):
    """Write the season file and the database into `directory`. Returns (season file, database)."""
    season_file, db_path = directory / SEASON_FILE, directory / DB_FILE
    season_file.write_text(season_toml(season), encoding="utf-8")
    init_season(db_path, season)
    first = season.start.astimezone(NEW_YORK).date()
    today = now.astimezone(NEW_YORK).date()
    clock = Clock(season.start)
    market = SampleMarket(first, clock)
    calendar = market.calendar
    usage = UsageStore(db_path, clock)
    try:
        strategies, events = _plan(season, calendar, market, usage, first, today, now)
        registry = build_registry(season, {s.id: (lambda s=s: s) for s in strategies})
        runner = Runner(db_path, season, registry, market, clock)
        valuer = Valuer(db_path, season, market, clock)
        for at, _n, kind, args in sorted(events, key=lambda e: e[:2]):
            clock.now = at
            if kind == "run":
                runner.run_slot(*args)
            elif kind == "missed_run":
                clock.now = at + LATE
                runner.run_slot(*args)
            elif kind == "manual":
                runner.run_now(*args)
            elif kind == "snapshot":
                valuer.snapshot_slot(at)
            elif kind == "missed_snapshot":
                clock.now = at + LATE
                valuer.snapshot_slot(at)
    finally:
        usage.close()
    return season_file, db_path


def _plan(season, calendar, market, usage, first, today, now):
    """The strategies and the time-ordered events of the sample season."""
    stocks = (market_days("decide", time(9, 45)), market_interval("stops", 30))
    crypto = (every_day("decide", 240), every_day("stops", 30))
    trailing = (weekly("pick", time(9, 35)), market_interval("checks", 5))
    oversold = (weekly("scan", time(9, 45)), market_days("exits", time(15, 45)), market_interval("stops", 30))
    made = {cid: SampleStrategy(cid, schedules) for cid, schedules in (
        ("ai-claude-stocks", stocks), ("ai-openai-stocks", stocks), ("ai-nemotron-stocks", stocks),
        ("ai-claude-crypto", crypto), ("ai-openai-crypto", crypto), ("ai-nemotron-crypto", crypto),
        ("trailing-stop", trailing), ("oversold", oversold))}
    days = []  # trading days before today
    day = first
    while day < today:
        if calendar.is_trading_day(day):
            days.append(day)
        day += timedelta(days=1)
    events = []

    def add(cid, schedule, at, action, kind="run"):
        at = at.astimezone(UTC)
        made[cid].plan[(schedule, None if kind == "manual" else at)] = action
        events.append((at, len(events), kind, (cid, schedule) if kind == "manual" else (cid, schedule, at)))

    def stock_slot(schedule, day, wall=time(9, 45)):
        return _day_slot(schedule, calendar, day, wall)

    def crypto_slot(n):
        return _day_slot(crypto[0], calendar, first + timedelta(days=n), time(12, 0))

    a = "ai-claude-stocks"
    add(a, "decide", stock_slot(stocks[0], days[0]), decide(usage, [
        ("buy", "AAPL", "20000.00", "Services revenue keeps compounding and the pullback looks done."),
        ("buy", "MSFT", "15000.00", "Cloud growth should re-accelerate this quarter."),
    ], failed_first=True))
    add(a, "decide", stock_slot(stocks[0], days[6]), decide(usage, [
        ("sell", "MSFT", "1", "The cloud thesis broke: cut the loss."),
        ("sell", "AAPL", "0.5", "Take half the gain after a strong run."),
    ]))
    # The error, missed and manual dry runs sit in the last days, inside the status page's 7-day run timeline.
    add(a, "decide", datetime.combine(days[-1], time(11, 0), tzinfo=NEW_YORK), decide(usage, [
        ("buy", "NVDA", "1000.00", "Manual dry run: a small test buy."),
    ]), kind="manual")
    b = "ai-openai-stocks"
    add(b, "decide", stock_slot(stocks[0], days[1]), decide(usage, [
        ("buy", "NVDA", "25000.00", "Data-centre demand is still ahead of supply."),
    ]))
    add(b, "decide", stock_slot(stocks[0], days[9]), decide(usage, [
        ("sell", "NVDA", "1", "Target reached: lock in the gain."),
    ]))
    add(b, "decide", stock_slot(stocks[0], days[11]), decide(usage, [
        ("buy", "XOM", "10000.00", "Cheap energy exposure as a hedge."),
    ]))
    c = "ai-nemotron-stocks"
    add(c, "decide", stock_slot(stocks[0], days[2]), decide(usage, [
        ("buy", "XOM", "10000.00", "Steady cash flows at a fair price."),
    ]))
    add(c, "decide", stock_slot(stocks[0], days[-3]), fail("sample: the model reply could not be read twice"))
    add(c, "decide", stock_slot(stocks[0], days[-2]), None, kind="missed_run")

    add("ai-claude-crypto", "decide", crypto_slot(1), decide(usage, [
        ("buy", "BTC/USD", "20000.00", "Momentum is building after the halving drift."),
    ]))
    add("ai-claude-crypto", "decide", crypto_slot(12), decide(usage, [
        ("sell", "BTC/USD", "0.5", "Trim into strength."),
    ]))
    add("ai-openai-crypto", "decide", crypto_slot(2), decide(usage, [
        ("buy", "ETH/USD", "10000.00", "Staking yield makes the dip attractive."),
    ]))
    add("ai-openai-crypto", "decide", crypto_slot(10), decide(usage, [
        ("sell", "ETH/USD", "1", "The trend kept falling: exit."),
    ]))
    add("ai-nemotron-crypto", "decide", crypto_slot(3), decide(usage, [
        ("buy", "BTC/USD", "5000.00", "A small starter position."),
    ]))

    t = "trailing-stop"
    picks = slots(trailing[0], calendar, season.start, datetime.combine(today, time(0), tzinfo=NEW_YORK))
    add(t, "pick", picks[0], pick(usage, "KO", "20000.00", "A defensive name sitting on long-term support."))
    ko_sell = days[days.index(picks[0].astimezone(NEW_YORK).date()) + 6]
    add(t, "checks", stock_slot(trailing[1], ko_sell, time(10, 0)), sell_on_report(
        {"kind": "checks", "orders": [{"seq": 0, "symbol": "KO", "reason": "stop_loss"}]}, "KO"))
    add(t, "pick", picks[1], pick(usage, "PG", "20000.00", "Pricing power and a calm chart."))

    o = "oversold"
    scans = slots(oversold[0], calendar, season.start, datetime.combine(today, time(0), tzinfo=NEW_YORK))
    scan_day = days.index(scans[0].astimezone(NEW_YORK).date())
    add(o, "scan", scans[0], scan(market, calendar, [
        ("PFE", "-96.5", "buy", 7), ("LLY", "-91.2", "buy", 6), ("MRK", "-84.0", "quality_failed", 3)]))
    add(o, "exits", stock_slot(oversold[1], days[scan_day + 6], time(15, 45)), sell_on_report(
        exits_report(market, calendar, "PFE", "recovered"), "PFE"))
    add(o, "stops", stock_slot(oversold[2], days[scan_day + 8], time(10, 30)), sell_on_report(None, "LLY"))
    add(o, "scan", scans[1], scan(market, calendar, [("MRK", "-93.1", "buy", 6), ("LLY", "-88.4", "buy", 5)]))

    snapshots = valuation_slots(season, season.start, now + timedelta(microseconds=1))
    for n, at in enumerate(snapshots):
        if n == 2:
            events.append((at, len(events), "missed_snapshot", ()))
            continue
        if n == 8:
            market.missing.add((at, "AAPL"))  # a held symbol with no quote: the snapshot is stale
        events.append((at, len(events), "snapshot", ()))
    return list(made.values()), events


def _fill_or_remove(directory, season, now):
    try:
        return _fill(directory, season, now)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def seed(directory, now):
    """Create `directory` (it must not exist) and write the sample season. Returns (season file, database)."""
    season = sample_season(now)
    directory = Path(directory)
    directory.mkdir()
    return _fill_or_remove(directory, season, now)


def main(argv=None, out=print, now=None):
    """Exit 0 written, 1 refused or failed (nothing left behind), 2 bad arguments (DIR exists)."""
    parser = argparse.ArgumentParser(description="Write a sample season to look at the leaderboard pages.")
    parser.add_argument("--dir", help="new directory to write into (must not exist; default: a new temporary one)")
    args = parser.parse_args(argv)
    now = now or datetime.now(UTC)
    if args.dir is not None and Path(args.dir).exists():
        out(f"error: {args.dir} already exists: give a directory that does not exist")
        return 2
    try:
        season = sample_season(now)
    except Refused as exc:
        out(f"error: {exc}")
        return 1
    try:
        if args.dir is None:
            directory = Path(tempfile.mkdtemp(prefix="market2027-sample-"))
        else:
            directory = Path(args.dir)
            directory.mkdir()
    except OSError as exc:
        out(" ".join(f"error: {exc}".split()))
        return 2
    try:
        season_file, db_path = _fill_or_remove(directory, season, now)
    except (OSError, ValueError, sqlite3.Error) as exc:
        out(" ".join(f"error: {exc}".split()))
        return 1
    out(f"season file: {season_file}")
    out(f"database: {db_path}")
    out(f"venv/bin/python app.py --db {shlex.quote(str(db_path))} --season {shlex.quote(str(season_file))}")
    return 0


if __name__ == "__main__":
    logging.getLogger("runner").setLevel(logging.CRITICAL)  # the planned error run would print a traceback
    sys.exit(main())
