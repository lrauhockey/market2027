import importlib.util
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import requests

from marketdata.alpaca import AlpacaProvider
from marketdata.base import MarketDataError
from marketdata.universe import load_universe

ROOT = Path(__file__).resolve().parent.parent

KEY = "test-key"
SECRET = "test-secret"


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, text=None):
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text if text is not None else json.dumps(body or {})


class FakeSession:
    """Answers each GET with handler(path, params); records every call."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params), "headers": headers, "timeout": timeout})
        return self.handler(url.removeprefix("https://data.alpaca.markets"), params)


def snapshot(price="100.5", t="2027-01-04T15:00:00Z", bid="100.4", ask="100.6"):
    return {"latestTrade": {"p": price, "t": t}, "latestQuote": {"bp": bid, "ap": ask}}


def make(handler, sleeps=None, feed="iex"):
    session = FakeSession(handler)
    sleep = sleeps.append if sleeps is not None else (lambda seconds: None)
    return AlpacaProvider(KEY, SECRET, feed=feed, session=session, sleep=sleep), session


def raw(text):
    """A handler returning the same raw JSON text, so numbers keep their exact digits."""
    return lambda path, params: FakeResponse(text=text)


def test_empty_keys_raise_naming_the_variables():
    for key, secret in (("", SECRET), (KEY, ""), ("", "")):
        with pytest.raises(MarketDataError, match="ALPACA_KEY1.*ALPACA_SECRET1"):
            AlpacaProvider(key, secret, session=FakeSession(None))


def test_stock_quotes_parse_decimals_and_nanosecond_timestamps():
    provider, session = make(raw(
        '{"SPY": {"latestTrade": {"p": 123.456, "t": "2027-01-04T15:30:01.123456789Z"},'
        ' "latestQuote": {"bp": 123.45, "ap": 123.47}}}'
    ))
    quote = provider.latest_quotes(["SPY"], "stock")["SPY"]
    assert quote.price == Decimal("123.456") and type(quote.price) is Decimal
    assert quote.bid == Decimal("123.45") and type(quote.bid) is Decimal
    assert quote.ask == Decimal("123.47") and type(quote.ask) is Decimal
    assert quote.timestamp == datetime(2027, 1, 4, 15, 30, 1, 123456, tzinfo=UTC)
    assert quote.asset_class == "stock" and quote.feed == "iex"
    call = session.calls[0]
    assert call["url"] == "https://data.alpaca.markets/v2/stocks/snapshots"
    assert call["params"] == {"symbols": "SPY", "feed": "iex"}
    assert call["headers"] == {"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET}
    assert call["timeout"]


def test_crypto_quotes_are_the_bid_ask_midpoint_at_the_quote_time():
    provider, session = make(raw(
        '{"snapshots": {"BTC/USD": {"latestTrade": {"p": 95000.12345678, "t": "2027-01-04T15:00:00.5Z"},'
        ' "latestQuote": {"bp": 95000.1, "ap": 95000.25, "t": "2027-01-04T15:20:00.123456789Z"}},'
        ' "ETH/USD": {"latestQuote": {"bp": 2000, "ap": 2001, "t": "2027-01-04T15:20:01Z"}}}}'
    ))
    quotes = provider.latest_quotes(["BTC/USD", "ETH/USD"], "crypto")
    quote = quotes["BTC/USD"]
    assert quote.price == Decimal("95000.175") and type(quote.price) is Decimal
    assert (quote.bid, quote.ask) == (Decimal("95000.1"), Decimal("95000.25"))
    assert quote.timestamp == datetime(2027, 1, 4, 15, 20, 0, 123456, tzinfo=UTC)
    assert quote.asset_class == "crypto" and quote.feed == "crypto-us"
    assert quotes["ETH/USD"].price == Decimal("2000.5")  # no last trade needed
    assert session.calls[0]["url"] == "https://data.alpaca.markets/v1beta3/crypto/us/snapshots"
    assert session.calls[0]["params"] == {"symbols": "BTC/USD,ETH/USD"}


@pytest.mark.parametrize("latest_quote", [
    None,
    {"ap": 2, "t": "2027-01-04T15:00:00Z"},
    {"bp": 1, "t": "2027-01-04T15:00:00Z"},
    {"bp": 0, "ap": 2, "t": "2027-01-04T15:00:00Z"},
    {"bp": 1, "ap": -2, "t": "2027-01-04T15:00:00Z"},
    {"bp": 2, "ap": 1, "t": "2027-01-04T15:00:00Z"},
    {"bp": 1, "ap": 2},
    {"bp": 1, "ap": 2, "t": "soon"},
])
def test_unusable_crypto_bid_ask_is_absent_not_the_last_trade(latest_quote):
    snapshot = {"latestTrade": {"p": 1.5, "t": "2027-01-04T15:00:00Z"}}
    if latest_quote is not None:
        snapshot["latestQuote"] = latest_quote
    provider, _ = make(lambda path, params: FakeResponse(body={"snapshots": {"BTC/USD": snapshot}}))
    assert provider.latest_quotes(["BTC/USD"], "crypto") == {}


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999999"])
def test_non_finite_or_overflowing_crypto_bid_ask_is_absent(value):
    provider, _ = make(raw(
        '{"snapshots": {"BTC/USD": {"latestQuote": {"bp": 9e999999, "ap": ' + value
        + ', "t": "2027-01-04T15:00:00Z"}}}}'
    ))
    assert provider.latest_quotes(["BTC/USD"], "crypto") == {}


def test_missing_symbol_absent_while_others_returned():
    body = {"SPY": snapshot(), "NULLED": None, "NOTRADE": {"latestQuote": {"bp": 1, "ap": 2}}, "AAPL": snapshot()}
    provider, _ = make(lambda path, params: FakeResponse(body=body))
    result = provider.latest_quotes(["SPY", "GONE", "NULLED", "NOTRADE", "AAPL"], "stock")
    assert set(result) == {"SPY", "AAPL"}


def test_quote_without_latest_quote_has_no_bid_or_ask():
    body = {"SPY": {"latestTrade": {"p": 1, "t": "2027-01-04T15:00:00Z"}}}
    provider, _ = make(lambda path, params: FakeResponse(body=body))
    quote = provider.latest_quotes(["SPY"], "stock")["SPY"]
    assert quote.bid is None and quote.ask is None


def test_429_then_success_sleeps_with_backoff():
    responses = [FakeResponse(429), FakeResponse(429), FakeResponse(body={"SPY": snapshot()})]
    sleeps = []
    provider, session = make(lambda path, params: responses.pop(0), sleeps)
    assert set(provider.latest_quotes(["SPY"], "stock")) == {"SPY"}
    assert sleeps == [1, 2]
    assert len(session.calls) == 3
    assert provider.retries_seen == 2


def test_429_honours_retry_after():
    responses = [FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(body={"SPY": snapshot()})]
    sleeps = []
    provider, _ = make(lambda path, params: responses.pop(0), sleeps)
    assert "SPY" in provider.latest_quotes(["SPY"], "stock")
    assert sleeps == [7]


def test_429_four_times_raises():
    sleeps = []
    provider, session = make(lambda path, params: FakeResponse(429), sleeps)
    with pytest.raises(MarketDataError, match="429"):
        provider.latest_quotes(["SPY"], "stock")
    assert len(session.calls) == 4
    assert sleeps == [1, 2, 4]


def test_other_error_raises_with_status_and_path_without_keys():
    provider, _ = make(lambda path, params: FakeResponse(403, text='{"message":"forbidden"}'))
    with pytest.raises(MarketDataError) as info:
        provider.latest_quotes(["SPY"], "stock")
    message = str(info.value)
    assert "403" in message and "/v2/stocks/snapshots" in message
    assert KEY not in message and SECRET not in message


def test_connection_error_raises_market_data_error():
    def handler(path, params):
        raise requests.ConnectionError("down")

    provider, _ = make(handler)
    with pytest.raises(MarketDataError):
        provider.latest_quotes(["SPY"], "stock")


def test_500_symbols_go_in_three_batches():
    def handler(path, params):
        return FakeResponse(body={symbol: snapshot() for symbol in params["symbols"].split(",")})

    symbols = [f"S{i:03d}" for i in range(500)]
    provider, session = make(handler)
    result = provider.latest_quotes(symbols, "stock")
    assert len(result) == 500 and set(result) == set(symbols)
    assert len(session.calls) == 3
    assert all(call["url"].endswith("/v2/stocks/snapshots") for call in session.calls)
    assert all(len(call["params"]["symbols"].split(",")) <= 200 for call in session.calls)


def stock_bar(t, close):
    return {"t": t, "o": close, "h": close, "l": close, "c": close, "v": 1000}


def test_bars_follow_next_page_token():
    pages = {
        None: {"bars": {"SPY": [stock_bar("2027-01-04T05:00:00Z", 1)]}, "next_page_token": "p2"},
        "p2": {"bars": {"SPY": [stock_bar("2027-01-05T05:00:00Z", 2)],
                        "AAPL": [stock_bar("2027-01-05T05:00:00Z", 3)]}, "next_page_token": "p3"},
        "p3": {"bars": {"SPY": [stock_bar("2027-01-06T05:00:00Z", 4)]}, "next_page_token": None},
    }
    provider, session = make(lambda path, params: FakeResponse(body=pages[params.get("page_token")]))
    result = provider.daily_bars(["SPY", "AAPL"], "stock", date(2027, 1, 4), date(2027, 1, 6))
    assert [bar.day for bar in result["SPY"]] == [date(2027, 1, 4), date(2027, 1, 5), date(2027, 1, 6)]
    assert [bar.close for bar in result["SPY"]] == [1, 2, 4]
    assert len(result["AAPL"]) == 1
    assert len(session.calls) == 3
    params = session.calls[0]["params"]
    assert session.calls[0]["url"] == "https://data.alpaca.markets/v2/stocks/bars"
    assert params["timeframe"] == "1Day" and params["adjustment"] == "split" and params["feed"] == "iex"


def test_bar_fields_are_exact_decimals():
    provider, _ = make(raw(
        '{"bars": {"SPY": [{"t": "2027-01-04T05:00:00Z", "o": 123.456, "h": 124.1, "l": 122.05,'
        ' "c": 123.5, "v": 1234567}]}, "next_page_token": null}'
    ))
    bar = provider.daily_bars(["SPY"], "stock", date(2027, 1, 4), date(2027, 1, 4))["SPY"][0]
    assert bar.open == Decimal("123.456") and type(bar.open) is Decimal
    assert bar.high == Decimal("124.1") and bar.low == Decimal("122.05") and bar.close == Decimal("123.5")
    assert bar.volume == Decimal(1234567) and type(bar.volume) is Decimal


def test_bar_days_new_york_for_stocks_utc_for_crypto():
    # 2027-01-05T03:00Z is still Jan 4 in New York but Jan 5 in UTC.
    body = {"bars": {"X": [stock_bar("2027-01-05T03:00:00Z", 1)]}}
    provider, session = make(lambda path, params: FakeResponse(body=body))
    stock = provider.daily_bars(["X"], "stock", date(2027, 1, 4), date(2027, 1, 5))
    crypto = provider.daily_bars(["X"], "crypto", date(2027, 1, 4), date(2027, 1, 5))
    assert stock["X"][0].day == date(2027, 1, 4)
    assert crypto["X"][0].day == date(2027, 1, 5)
    assert session.calls[1]["url"] == "https://data.alpaca.markets/v1beta3/crypto/us/bars"
    assert "feed" not in session.calls[1]["params"]


def test_bars_outside_range_dropped():
    body = {"bars": {"SPY": [stock_bar(f"2027-01-0{d}T05:00:00Z", d) for d in (4, 5, 6, 7)]}}
    provider, _ = make(lambda path, params: FakeResponse(body=body))
    result = provider.daily_bars(["SPY"], "stock", date(2027, 1, 5), date(2027, 1, 6))
    assert [bar.day for bar in result["SPY"]] == [date(2027, 1, 5), date(2027, 1, 6)]


def test_every_url_is_on_the_data_host():
    def handler(path, params):
        if path.endswith("bars"):
            return FakeResponse(body={"bars": {}})
        if path.startswith("/v1beta3"):
            return FakeResponse(body={"snapshots": {}})
        return FakeResponse(body={})

    provider, session = make(handler)
    provider.latest_quotes(["SPY"], "stock")
    provider.latest_quotes(["BTC/USD"], "crypto")
    provider.daily_bars(["SPY"], "stock", date(2027, 1, 4), date(2027, 1, 8))
    provider.daily_bars(["BTC/USD"], "crypto", date(2027, 1, 4), date(2027, 1, 8))
    assert len(session.calls) == 4
    assert all(call["url"].startswith("https://data.alpaca.markets/") for call in session.calls)


def test_check_data_counts_crypto_staleness_from_the_bid_ask_time(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("check_data", ROOT / "scripts" / "check_data.py")
    check_data = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_data)
    monkeypatch.setattr(check_data, "UNIVERSES", (("crypto", "crypto"),))
    now = datetime.now(UTC)
    fresh, old = now.strftime("%Y-%m-%dT%H:%M:%SZ"), (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def handler(path, params):
        symbols = params["symbols"].split(",")
        body = {s: {"latestTrade": {"p": 1, "t": old}, "latestQuote": {"bp": 1, "ap": 2, "t": fresh}}
                for s in symbols[1:]}
        body[symbols[0]] = {"latestTrade": {"p": 1, "t": fresh}, "latestQuote": {"bp": 1, "ap": 2, "t": old}}
        return FakeResponse(body={"snapshots": body})

    provider, _ = make(handler)
    check_data.check_universes(provider)
    out = capsys.readouterr().out
    assert f"{len(load_universe('crypto'))} of {len(load_universe('crypto'))} symbols" in out
    assert "  stale now: 1\n" in out
