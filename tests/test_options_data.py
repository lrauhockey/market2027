"""Options market data: Alpaca quotes, chains and raw bars on a mocked session, and every wrapper."""
import importlib.util
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import worker
from engine.options import parse_contract
from marketdata.alpaca import AlpacaProvider
from marketdata.base import Bar, MarketDataError, Quote
from marketdata.cache import CachedProvider
from marketdata.fake import FakeProvider
from tests.test_marketdata_alpaca import KEY, SECRET, FakeResponse, FakeSession, raw

D = Decimal
ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
QUOTES = "/v1beta1/options/quotes/latest"
T = "2027-01-11T15:00:00Z"


def make(handler, options_feed="indicative"):
    session = FakeSession(handler)
    return AlpacaProvider(KEY, SECRET, session=session, sleep=lambda s: None, options_feed=options_feed), session


def fixture(name):
    return (FIXTURES / name).read_text()


# ---- latest quotes ----

def test_option_quotes_are_the_bid_ask_midpoint_at_the_quote_time():
    provider, session = make(raw(
        '{"quotes": {"XYZ270125P00045000": {"ap": 0.9, "as": 10, "ax": "J", "bp": 0.8, "bs": 5, "bx": "A",'
        ' "c": " ", "t": "2027-01-11T15:00:01.123456789Z"}}}'
    ))
    quote = provider.latest_quotes(["XYZ270125P00045000"], "option")["XYZ270125P00045000"]
    assert (quote.bid, quote.ask, quote.price) == (D("0.8"), D("0.9"), D("0.85"))
    assert type(quote.bid) is Decimal and type(quote.price) is Decimal
    assert quote.timestamp == datetime(2027, 1, 11, 15, 0, 1, 123456, tzinfo=UTC)
    assert (quote.asset_class, quote.feed) == ("option", "indicative")
    [call] = session.calls
    assert call["url"] == "https://data.alpaca.markets" + QUOTES
    assert call["params"] == {"symbols": "XYZ270125P00045000", "feed": "indicative"}


def test_option_quotes_use_the_configured_feed():
    provider, session = make(raw('{"quotes": {}}'), options_feed="opra")
    assert provider.latest_quotes(["XYZ270125P00045000"], "option") == {}
    assert session.calls[0]["params"]["feed"] == "opra"


def test_real_latest_quotes_reply_layout():
    # Captured 2026-11-28 (free plan, indicative): an expired contract asked for is absent from the reply.
    provider, _ = make(raw(fixture("alpaca_option_quotes_latest.json")))
    symbols = ["KO261211P00087000", "KO261211P00086000", "KO250117P00060000"]
    quotes = provider.latest_quotes(symbols, "option")
    # KO261211P00086000 has a zero bid: absent. The expired one is not in the reply.
    assert set(quotes) == {"KO261211P00087000"}
    assert (quotes["KO261211P00087000"].bid, quotes["KO261211P00087000"].ask) == (D("0.03"), D("0.27"))


@pytest.mark.parametrize("latest_quote", [
    None, "text", [],
    {"ap": 2, "t": T}, {"bp": 1, "t": T}, {"bp": 0, "ap": 2, "t": T}, {"bp": 1, "ap": 0, "t": T},
    {"bp": -1, "ap": 2, "t": T}, {"bp": 2, "ap": 1, "t": T}, {"bp": 1, "ap": 2},
    {"bp": 1, "ap": 2, "t": "soon"}, {"bp": "abc", "ap": 2, "t": T}, {"bp": True, "ap": 2, "t": T},
    {"bp": None, "ap": 2, "t": T},
])
def test_quote_rule_drops_each_bad_case(latest_quote):
    body = {"quotes": {"XYZ270125P00045000": latest_quote, "XYZ270125P00046000": {"bp": 1, "ap": 2, "t": T}}}
    provider, _ = make(lambda path, params: FakeResponse(body=body))
    assert set(provider.latest_quotes(["XYZ270125P00045000", "XYZ270125P00046000"], "option")) == {
        "XYZ270125P00046000"}


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "-1e999999"])
def test_non_finite_option_bid_or_ask_is_absent(value):
    provider, _ = make(raw('{"quotes": {"XYZ270125P00045000": {"bp": 1, "ap": ' + value + ', "t": "' + T + '"}}}'))
    assert provider.latest_quotes(["XYZ270125P00045000"], "option") == {}


def test_a_symbol_alpaca_cannot_take_is_never_sent_and_others_still_quote():
    def handler(path, params):
        for symbol in params["symbols"].split(","):
            if not (symbol[:1].isalpha() and len(symbol) <= 21 and symbol.isupper()):
                return FakeResponse(400, text=fixture("alpaca_option_quotes_bad_symbol.json"))
        return FakeResponse(body={"quotes": {s: {"bp": 1, "ap": 2, "t": T} for s in params["symbols"].split(",")}})

    provider, session = make(handler)
    symbols = ["XYZ270125P00045000", "ABCDEF270125P00045000", "BAD", "xyz270125P00045000", "BRK.B270125P00045000",
               "XYZ1270125P00045000"]
    assert set(provider.latest_quotes(symbols, "option")) == {"XYZ270125P00045000", "XYZ1270125P00045000"}
    assert session.calls[0]["params"]["symbols"] == "XYZ270125P00045000,XYZ1270125P00045000"


def test_a_real_provider_failure_still_raises():
    provider, _ = make(lambda path, params: FakeResponse(400, text=fixture("alpaca_option_quotes_bad_symbol.json")))
    with pytest.raises(MarketDataError, match="HTTP 400"):
        provider.latest_quotes(["XYZ270125P00045000"], "option")
    for body in ("{}", '{"quotes": []}', "[]"):
        provider, _ = make(raw(body))
        with pytest.raises(MarketDataError, match="no quotes object"):
            provider.latest_quotes(["XYZ270125P00045000"], "option")


def test_option_quotes_go_in_batches_of_100():
    symbols = [f"XYZ270125P{n:08d}" for n in range(1000, 1250)]
    provider, session = make(lambda path, params: FakeResponse(body={"quotes": {}}))
    provider.latest_quotes(symbols + symbols[:5], "option")
    assert [len(c["params"]["symbols"].split(",")) for c in session.calls] == [100, 100, 50]


# ---- chain ----

def chain_handler(pages):
    """Returns pages in order; records the page_token each request sent."""
    def handler(path, params):
        return FakeResponse(text=pages.pop(0))
    return handler


def test_chain_path_params_and_pagination():
    page1 = {"next_page_token": "tok1", "snapshots": {
        "XYZ270125P00045000": {"latestQuote": {"bp": 0.8, "ap": 0.9, "t": T}}}}
    page2 = {"next_page_token": None, "snapshots": {
        "XYZ270122P00044000": {"latestQuote": {"bp": 0.5, "ap": 0.6, "t": T}}}}
    provider, session = make(chain_handler([json.dumps(page1), json.dumps(page2)]))
    chain = provider.option_chain("XYZ", "put", date(2027, 1, 18), date(2027, 2, 1), D("42.75"), D("47.25"))
    assert set(chain) == {"XYZ270125P00045000", "XYZ270122P00044000"}
    assert chain["XYZ270125P00045000"].price == D("0.85")
    first, second = session.calls
    assert first["url"] == "https://data.alpaca.markets/v1beta1/options/snapshots/XYZ"
    assert first["params"] == {"feed": "indicative", "type": "put", "expiration_date_gte": "2027-01-18",
                               "expiration_date_lte": "2027-02-01", "strike_price_gte": "42.75",
                               "strike_price_lte": "47.25", "limit": 1000}
    assert second["params"] == {**first["params"], "page_token": "tok1"}


def test_real_chain_reply_layouts():
    # Captured 2026-11-28: rows with only latestQuote, with trades and bars, and with greeks; a paged reply.
    pages = [fixture("alpaca_option_chain_page1.json"), fixture("alpaca_option_chain_empty.json")]
    provider, session = make(chain_handler(pages))
    chain = provider.option_chain("KO", "put", date(2026, 12, 11), date(2026, 12, 18), D(85), D(92))
    # Three rows, all parse; two have a zero bid (after the early close) and are absent.
    assert set(chain) == {"KO261211P00087000"}
    assert len(session.calls) == 2
    rows = json.loads(fixture("alpaca_option_chain_page1.json"))["snapshots"]
    assert all(parse_contract(s) is not None for s in rows)


def test_chain_drops_rows_that_do_not_match_the_request():
    good = {"latestQuote": {"bp": 1, "ap": 2, "t": T}}
    body = {"next_page_token": None, "snapshots": {
        "XYZ270125P00045000": good,
        "XYZ1270125P00045000": good,  # adjusted contract: another root
        "XYZ270125C00045000": good,  # a call
        "XYZ270110P00045000": good, "XYZ270210P00045000": good,  # expiry out of range
        "XYZ270125P00040000": good, "XYZ270125P00050000": good,  # strike out of range
        "garbage": good,
        "XYZ270125P00046000": {"latestTrade": {"p": 1, "t": T}},  # no quote
        "XYZ270125P00044000": None,
    }}
    provider, _ = make(lambda path, params: FakeResponse(body=body))
    assert set(provider.option_chain("XYZ", "put", date(2027, 1, 18), date(2027, 2, 1), D(42), D(47))) == {
        "XYZ270125P00045000"}


def test_chain_errors():
    provider, session = make(lambda path, params: FakeResponse(body={}))
    assert provider.option_chain("BRK.B", "put", date(2027, 1, 18), date(2027, 2, 1), D(1), D(2)) == {}
    assert session.calls == []  # no standard contracts: no request
    with pytest.raises(MarketDataError, match="no snapshots"):
        provider.option_chain("XYZ", "put", date(2027, 1, 18), date(2027, 2, 1), D(1), D(2))
    with pytest.raises(ValueError):
        provider.option_chain("XYZ", "straddle", date(2027, 1, 18), date(2027, 2, 1), D(1), D(2))
    provider, _ = make(lambda path, params: FakeResponse(500, text="down"))
    with pytest.raises(MarketDataError, match="HTTP 500"):
        provider.option_chain("XYZ", "call", date(2027, 1, 18), date(2027, 2, 1), D(1), D(2))


# ---- bars ----

def test_daily_bars_send_the_adjustment():
    provider, session = make(lambda path, params: FakeResponse(body={"bars": {}}))
    provider.daily_bars(["XYZ"], "stock", date(2027, 1, 25), date(2027, 1, 25), adjustment="raw")
    provider.daily_bars(["XYZ"], "stock", date(2027, 1, 25), date(2027, 1, 25))
    assert [c["params"]["adjustment"] for c in session.calls] == ["raw", "split"]
    with pytest.raises(ValueError, match="adjustment"):
        provider.daily_bars(["XYZ"], "stock", date(2027, 1, 25), date(2027, 1, 25), adjustment="all")


def test_every_option_url_is_on_the_data_host():
    def handler(path, params):
        if path.endswith("bars"):
            return FakeResponse(body={"bars": {}})
        if "snapshots" in path:
            return FakeResponse(body={"snapshots": {}})
        return FakeResponse(body={"quotes": {}})

    provider, session = make(handler)
    provider.latest_quotes(["XYZ270125P00045000"], "option")
    provider.option_chain("XYZ", "call", date(2027, 1, 18), date(2027, 2, 1), D(1), D(2))
    provider.daily_bars(["XYZ"], "stock", date(2027, 1, 25), date(2027, 1, 25), adjustment="raw")
    assert len(session.calls) == 3
    assert all(c["url"].startswith("https://data.alpaca.markets/") for c in session.calls)


# ---- wrappers ----

class Counting(FakeProvider):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.chain_calls = 0
        self.bar_calls = []

    def option_chain(self, *args):
        self.chain_calls += 1
        return super().option_chain(*args)

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        self.bar_calls.append(adjustment)
        return super().daily_bars(symbols, asset_class, start, end, adjustment)


def oq(symbol, bid, ask, at=datetime(2027, 1, 11, 15, 0, tzinfo=UTC)):
    return Quote(symbol, "option", (D(bid) + D(ask)) / 2, D(bid), D(ask), at, "fake")


def test_fake_option_chain_filters_like_alpaca():
    fake = FakeProvider()
    for q in (oq("XYZ270125P00045000", "0.8", "0.9"), oq("XYZ270125P00044000", "0", "0.9"),
              oq("XYZ270125C00045000", "0.8", "0.9"), oq("XYZ1270125P00045000", "0.8", "0.9"),
              oq("XYZ270210P00045000", "0.8", "0.9")):
        fake.set_quote(q)
    fake.set_quote(Quote("XYZ", "stock", D(50), None, None, datetime(2027, 1, 11, tzinfo=UTC), "fake"))
    assert set(fake.option_chain("XYZ", "put", date(2027, 1, 18), date(2027, 2, 1), D(40), D(50))) == {
        "XYZ270125P00045000"}
    assert set(fake.latest_quotes(["XYZ270125P00044000"], "option")) == {"XYZ270125P00044000"}
    with pytest.raises(ValueError):
        fake.daily_bars(["XYZ"], "stock", date(2027, 1, 1), date(2027, 1, 2), adjustment="none")


def test_cache_passes_the_chain_through_and_keys_bars_by_adjustment():
    one = D(1)
    inner = Counting(bars={"XYZ": [Bar(date(2027, 1, 25), one, one, one, one, one)]})
    inner.set_quote(oq("XYZ270125P00045000", "0.8", "0.9"))
    cached = CachedProvider(inner, lambda: datetime(2027, 1, 26, 15, tzinfo=UTC))
    for _ in range(2):
        assert set(cached.option_chain("XYZ", "put", date(2027, 1, 18), date(2027, 2, 1), D(40), D(50))) == {
            "XYZ270125P00045000"}
    assert inner.chain_calls == 2
    day = date(2027, 1, 25)
    cached.daily_bars(["XYZ"], "stock", day, day)
    cached.daily_bars(["XYZ"], "stock", day, day, adjustment="raw")
    cached.daily_bars(["XYZ"], "stock", day, day, adjustment="raw")
    assert inner.bar_calls == ["split", "raw"]
    with pytest.raises(ValueError):
        cached.daily_bars(["XYZ"], "stock", day, day, adjustment="none")


def test_locked_and_no_keys_providers():
    inner = Counting()
    inner.set_quote(oq("XYZ270125P00045000", "0.8", "0.9"))
    locked = worker.LockedProvider(inner)
    assert set(locked.option_chain("XYZ", "put", date(2027, 1, 18), date(2027, 2, 1), D(40), D(50))) == {
        "XYZ270125P00045000"}
    locked.daily_bars(["XYZ"], "stock", date(2027, 1, 25), date(2027, 1, 25), adjustment="raw")
    assert inner.bar_calls == ["raw"]
    nokeys = worker.NoKeysProvider()
    with pytest.raises(MarketDataError):
        nokeys.option_chain("XYZ", "put", date(2027, 1, 18), date(2027, 2, 1), D(40), D(50))
    with pytest.raises(MarketDataError):
        nokeys.daily_bars(["XYZ"], "stock", date(2027, 1, 25), date(2027, 1, 25), adjustment="raw")


def test_build_market_data_passes_the_options_feed(monkeypatch):
    monkeypatch.setattr(worker.config, "ALPACA_KEY1", "k")
    monkeypatch.setattr(worker.config, "ALPACA_SECRET1", "s")
    monkeypatch.setattr(worker.config, "ALPACA_OPTIONS_FEED", "opra")
    provider = worker.build_market_data(lambda: datetime.now(UTC), out=lambda line: None)
    assert provider._provider._provider.options_feed == "opra"


def test_calendar_opens_options_with_stocks():
    from marketdata.calendar import NEW_YORK, MarketCalendar
    calendar = MarketCalendar()
    for at in (datetime(2027, 1, 11, 9, 30, tzinfo=NEW_YORK), datetime(2027, 1, 11, 15, 59, tzinfo=NEW_YORK),
               datetime(2027, 1, 11, 16, 0, tzinfo=NEW_YORK), datetime(2027, 1, 9, 12, tzinfo=NEW_YORK),
               datetime(2027, 11, 26, 13, 0, tzinfo=NEW_YORK)):
        assert calendar.is_open("option", at) == calendar.is_open("stock", at)


# ---- check_data.py ----

MESSY = '{"message":\n"agreement\r\nis not\tsigned"}\n'  # an error body with a newline, CRLF and a tab


def load_check_data():
    spec = importlib.util.spec_from_file_location("check_data", ROOT / "scripts" / "check_data.py")
    check_data = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_data)
    return check_data


@pytest.mark.parametrize("opra_body, bad_body", [
    ('{"message":"OPRA agreement is not signed"}\n', fixture("alpaca_option_quotes_bad_symbol.json")),
    (MESSY, MESSY),
], ids=["live", "multi_line"])
def test_check_data_options_probe(monkeypatch, capsys, opra_body, bad_body):
    spec = importlib.util.spec_from_file_location("check_data", ROOT / "scripts" / "check_data.py")
    check_data = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_data)
    now = datetime.now(UTC)
    fresh = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    today = now.astimezone(check_data.NEW_YORK).date()
    expiry = (today + timedelta(days=14)).strftime("%y%m%d")

    def handler(path, params):
        if path == "/v2/stocks/snapshots":
            return FakeResponse(body={s: {"latestTrade": {"p": "50", "t": fresh}} for s in params["symbols"].split(",")})
        if path.startswith("/v1beta1/options/snapshots/"):
            root = path.rsplit("/", 1)[1]
            kind = "P" if params["type"] == "put" else "C"
            return FakeResponse(body={"next_page_token": None, "snapshots": {
                f"{root}{expiry}{kind}00045000": {"latestQuote": {"bp": 1, "ap": 1.2, "t": fresh}},
                f"{root}1{expiry}{kind}00046000": {"latestQuote": {"bp": 1, "ap": 1.2, "t": fresh}},
                f"{root}{expiry}{kind}00044000": {"latestQuote": {"bp": 0, "ap": 1.2, "t": fresh}}}})
        if params.get("feed") == "opra":
            return FakeResponse(403, text=opra_body)
        if params["symbols"] == "BAD":
            return FakeResponse(400, text=bad_body)
        known = [s for s in params["symbols"].split(",") if s.endswith("00045000") and s[:-15].isalpha()
                 and not s.startswith(("KO25", "ZZZZ"))]
        return FakeResponse(body={"quotes": {s: {"bp": 1, "ap": 1.2, "t": fresh} for s in known}})

    provider, _ = make(handler)
    monkeypatch.setattr(check_data.config, "ALPACA_KEY1", KEY)
    monkeypatch.setattr(check_data.config, "ALPACA_SECRET1", SECRET)
    monkeypatch.setattr(check_data, "AlpacaProvider",
                        lambda *a, **kw: AlpacaProvider(KEY, SECRET, session=FakeSession(handler), **kw))
    check_data.check_options(provider)
    out = capsys.readouterr().out
    assert "chain: 36 contracts returned for KO, PFE, BAC, CSCO, T, WFC, 24 parsed, 12 with a usable quote" in out
    assert "parse failures: 12; root " in out
    assert "latest quotes: 12 of 24 contracts have a usable quote (50%)" in out
    assert "median bid/ask spread: 0.2" in out
    assert "feed: indicative" in out
    lines = out.splitlines()
    [opra] = [line for line in lines if "opra feed for" in line]
    assert "not allowed (Alpaca returned HTTP 403" in opra and opra.endswith("signed\"})")
    assert "reply holds" in out and "KO250117P00060000" not in out.split("reply holds")[1].splitlines()[0]
    [bad] = [line for line in lines if "(BAD)" in line]
    assert "(BAD): Alpaca returned HTTP 400" in bad and bad.endswith("}")
    assert all(line.startswith(("Options", "  ")) for line in lines)


def test_check_data_prints_each_error_on_one_line(monkeypatch, capsys):
    check_data = load_check_data()
    monkeypatch.setattr(check_data, "AlpacaProvider",
                        lambda *a, **kw: AlpacaProvider(KEY, SECRET, session=FakeSession(
                            lambda path, params: FakeResponse(403, text=MESSY)), sleep=lambda s: None, **kw))
    provider, _ = make(raw('{}'))
    check_data.check_sip(provider)
    assert capsys.readouterr().out == (
        'sip feed for SPY: not allowed (Alpaca returned HTTP 403 for /v2/stocks/snapshots: {"message":'
        ' "agreement is not signed"})\n')

    def fail(provider):
        raise MarketDataError("down:\n<html>\r\n\t502</html>\n")
    monkeypatch.setattr(check_data.config, "ALPACA_KEY1", KEY)
    monkeypatch.setattr(check_data.config, "ALPACA_SECRET1", SECRET)
    monkeypatch.setattr(check_data, "check_universes", fail)
    assert check_data.main() == 1
    assert capsys.readouterr().out.splitlines()[-1] == "error: down: <html> 502</html>"
