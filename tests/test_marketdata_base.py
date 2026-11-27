from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from marketdata.base import Bar, Quote, is_stale
from marketdata.fake import FakeProvider

NOW = datetime(2027, 1, 4, 15, 0, tzinfo=UTC)


def quote(symbol, asset_class, age):
    return Quote(symbol, asset_class, Decimal("10.00"), None, None, NOW - age, "test")


def test_stock_quote_fresh_at_limit_and_stale_past_it():
    assert is_stale(quote("SPY", "stock", timedelta(minutes=15)), NOW) is False
    assert is_stale(quote("SPY", "stock", timedelta(minutes=15, seconds=1)), NOW) is True


def test_crypto_quote_fresh_at_limit_and_stale_past_it():
    assert is_stale(quote("BTC/USD", "crypto", timedelta(minutes=5)), NOW) is False
    assert is_stale(quote("BTC/USD", "crypto", timedelta(minutes=5, seconds=1)), NOW) is True


def test_crypto_limit_is_tighter_than_stock():
    age = timedelta(minutes=10)
    assert is_stale(quote("SPY", "stock", age), NOW) is False
    assert is_stale(quote("BTC/USD", "crypto", age), NOW) is True


def test_fake_provider_missing_symbol_is_absent():
    fake = FakeProvider(quotes={"SPY": quote("SPY", "stock", timedelta(0)), "AAPL": quote("AAPL", "stock", timedelta(0))})
    result = fake.latest_quotes(["SPY", "NOPE", "AAPL"], "stock")
    assert set(result) == {"SPY", "AAPL"}


def test_fake_provider_set_quote_replaces():
    fake = FakeProvider()
    fake.set_quote(quote("SPY", "stock", timedelta(0)))
    newer = Quote("SPY", "stock", Decimal("11.00"), None, None, NOW, "test")
    fake.set_quote(newer)
    assert fake.latest_quotes(["SPY"], "stock")["SPY"] == newer
    fake.set_quotes({})
    assert fake.latest_quotes(["SPY"], "stock") == {}


def test_fake_provider_bars_in_range_oldest_first():
    def bar(day):
        price = Decimal(1)
        return Bar(day, price, price, price, price, Decimal(100))

    fake = FakeProvider(bars={"SPY": [bar(date(2027, 1, 6)), bar(date(2027, 1, 4)), bar(date(2027, 1, 8))]})
    result = fake.daily_bars(["SPY", "NOPE"], "stock", date(2027, 1, 4), date(2027, 1, 6))
    assert [b.day for b in result["SPY"]] == [date(2027, 1, 4), date(2027, 1, 6)]
    assert "NOPE" not in result
    assert fake.calendar.is_trading_day(date(2027, 1, 4))
