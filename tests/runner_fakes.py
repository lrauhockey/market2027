"""Fakes shared by the runner, worker and command tests."""
import sqlite3
from concurrent.futures import Future
from datetime import time
from decimal import Decimal
from pathlib import Path

from engine.registry import build_registry
from engine.runner import Runner
from engine.schedule import market_days
from engine.season import init_season, load_season
from engine.strategy import Strategy
from marketdata.base import Bar, MarketDataError, Quote
from marketdata.calendar import MarketCalendar
from marketdata.fake import FakeProvider

ROOT = Path(__file__).resolve().parent.parent
SEASON = load_season(ROOT / "config" / "season.toml")
DEV_SEASON = load_season(ROOT / "config" / "season-dev.toml")
A = "ai-claude-stocks"
B = "oversold"
TABLES = ("competitors", "cash", "positions", "orders", "fills", "cash_journal")


class FakeClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class FreshQuotes(FakeProvider):
    """Quotes stamped with the clock's time, so they are never stale."""

    def __init__(self, clock, prices=None):
        super().__init__()
        self.clock = clock
        self.prices = dict(prices or {"SPY": "500.00", "XYZ": "100.00"})

    def latest_quotes(self, symbols, asset_class):
        return {
            s: Quote(s, asset_class, Decimal(self.prices[s]), None, None, self.clock(), "fake")
            for s in symbols if s in self.prices
        }


class Market:
    """Market data for valuation tests: quotes returned as set (no checks), counted calls."""

    def __init__(self, quotes=None, bars=None):
        self.calendar = MarketCalendar()
        self.quotes = dict(quotes or {})  # {(symbol, asset class): Quote or anything}
        self.bars = dict(bars or {})  # {symbol: [Bar, ...]}
        self.failing = set()  # asset classes (and "bars") whose calls raise MarketDataError
        self.quote_calls = []
        self.bar_calls = []

    def latest_quotes(self, symbols, asset_class):
        self.quote_calls.append((tuple(symbols), asset_class))
        if asset_class in self.failing:
            raise MarketDataError("quotes down")
        return {s: self.quotes[(s, asset_class)] for s in symbols if (s, asset_class) in self.quotes}

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        self.bar_calls.append((tuple(symbols), asset_class, start, end))
        if "bars" in self.failing:
            raise MarketDataError("bars down")
        return {s: list(self.bars[s]) for s in symbols if s in self.bars}


def quote(symbol, price, at, asset_class="stock"):
    return Quote(symbol, asset_class, Decimal(price) if isinstance(price, str) else price, None, None, at, "fake")


def bar(day, open_):
    price = Decimal(open_) if isinstance(open_, str) else open_
    return Bar(day, price, price, price, price, Decimal(1000))


class FakeStrategy(Strategy):
    def __init__(self, id, schedules=None, orders=(), action=None):
        self.id = id
        self.schedules = schedules or (market_days("d", time(9, 45)),)
        self.orders = orders
        self.action = action
        self.calls = []

    def run(self, context):
        self.calls.append(context)
        if self.action is not None:
            return self.action(context)
        return list(self.orders)


class SyncExecutor:
    """Runs each job at once, like a pool whose job finished before submit returned."""

    def __init__(self):
        self.jobs = 0

    def submit(self, fn, *args):
        self.jobs += 1
        future = Future()
        try:
            future.set_result(fn(*args))
        except Exception as exc:  # noqa: BLE001 - kept in the future, as a pool does
            future.set_exception(exc)
        return future

    def shutdown(self, wait=True):
        pass


def make_db(tmp_path, season=SEASON, name="season.db"):
    path = tmp_path / name
    init_season(path, season)
    return path


def make_runner(db, strategies, clock, market_data=None, season=SEASON, llm=None):
    registry = build_registry(season, {s.id: (lambda s=s: s) for s in strategies})
    return Runner(db, season, registry, market_data or FreshQuotes(clock), clock, llm)


def dump(db, tables=TABLES):
    conn = sqlite3.connect(db)
    try:
        return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in tables}
    finally:
        conn.close()
