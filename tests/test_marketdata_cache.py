from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from marketdata.base import Bar, Quote
from marketdata.cache import CachedProvider
from marketdata.fake import FakeProvider

START = datetime(2027, 1, 4, 15, 0, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


class Counting(FakeProvider):
    """A fake provider that records the symbols of every call."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.calls = []

    def latest_quotes(self, symbols, asset_class):
        self.calls.append(list(symbols))
        return super().latest_quotes(symbols, asset_class)

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        self.calls.append(list(symbols))
        return super().daily_bars(symbols, asset_class, start, end, adjustment)


def quote(symbol):
    return Quote(symbol, "stock", Decimal(10), None, None, START, "test")


def make():
    inner = Counting(quotes={s: quote(s) for s in ("SPY", "AAPL", "MSFT")})
    clock = Clock()
    return CachedProvider(inner, clock), inner, clock


def test_hit_within_ttl_makes_no_call():
    cached, inner, clock = make()
    first = cached.latest_quotes(["SPY", "AAPL"], "stock")
    clock.now = START + timedelta(seconds=59)
    second = cached.latest_quotes(["SPY", "AAPL"], "stock")
    assert first == second and set(second) == {"SPY", "AAPL"}
    assert inner.calls == [["SPY", "AAPL"]]


def test_after_ttl_refetches_once():
    cached, inner, clock = make()
    cached.latest_quotes(["SPY", "AAPL"], "stock")
    clock.now = START + timedelta(seconds=61)
    cached.latest_quotes(["SPY", "AAPL"], "stock")
    assert inner.calls == [["SPY", "AAPL"], ["SPY", "AAPL"]]


def test_only_uncached_symbols_fetched():
    cached, inner, _ = make()
    cached.latest_quotes(["SPY", "AAPL"], "stock")
    result = cached.latest_quotes(["SPY", "AAPL", "MSFT"], "stock")
    assert set(result) == {"SPY", "AAPL", "MSFT"}
    assert inner.calls == [["SPY", "AAPL"], ["MSFT"]]


def test_missing_symbols_not_cached():
    cached, inner, _ = make()
    assert set(cached.latest_quotes(["SPY", "NOPE"], "stock")) == {"SPY"}
    cached.latest_quotes(["SPY", "NOPE"], "stock")
    assert inner.calls == [["SPY", "NOPE"], ["NOPE"]]


def test_bars_cached_per_range_with_their_own_ttl():
    one = Decimal(1)
    bars = [Bar(date(2027, 1, d), one, one, one, one, one) for d in (4, 5, 6)]
    inner = Counting(bars={"SPY": bars})
    clock = Clock()
    cached = CachedProvider(inner, clock)
    jan4, jan6 = date(2027, 1, 4), date(2027, 1, 6)
    assert len(cached.daily_bars(["SPY"], "stock", jan4, jan6)["SPY"]) == 3
    clock.now = START + timedelta(minutes=59)
    cached.daily_bars(["SPY"], "stock", jan4, jan6)
    assert len(inner.calls) == 1
    cached.daily_bars(["SPY"], "stock", jan4, date(2027, 1, 5))
    assert len(inner.calls) == 2
    clock.now = START + timedelta(hours=1)
    cached.daily_bars(["SPY"], "stock", jan4, jan6)
    assert len(inner.calls) == 3
    assert cached.calendar is inner.calendar
