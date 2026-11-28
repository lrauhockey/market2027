import itertools
import json
import logging
import sqlite3
from datetime import date, timedelta
from decimal import Decimal

import pytest
import requests

from marketdata import sec
from marketdata.sec import FACTS_URL, TICKERS_URL, CompanyFacts, SecClient, Unavailable
from tests.sec_fakes import (
    CIKS,
    NOW,
    USER_AGENT,
    FakeResponse,
    FakeSession,
    facts_url,
    fixture,
    make_client,
)

D = Decimal
WEEK = timedelta(days=7)


def test_constructing_makes_no_request_and_no_file(tmp_path):
    session = FakeSession()
    SecClient(USER_AGENT, tmp_path / "sub" / "sec_cache.db", session=session)
    assert session.calls == [] and list(tmp_path.iterdir()) == []


def test_only_the_two_sec_urls():
    assert TICKERS_URL == "https://www.sec.gov/files/company_tickers.json"
    assert FACTS_URL.format(cik="0000320193") == "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"
    assert sec.DEFAULT_CACHE == sec.Path(__file__).resolve().parent.parent / "data" / "sec_cache.db"


def test_lookup_returns_facts_with_decimals_and_one_request_per_url(tmp_path):
    client, session, _time = make_client(tmp_path)
    found = client.lookup(["SAMP", "FIVE"], NOW)
    assert session.urls() == [TICKERS_URL, facts_url("SAMP"), facts_url("FIVE")]
    sample = found["SAMP"]
    assert isinstance(sample, CompanyFacts) and sample.cik == "0000320193"
    assert sample.period_end == date(2024, 12, 31)
    assert sample.values["Liabilities"] == D(300 * 10 ** 9) and type(sample.values["Liabilities"]) is Decimal
    assert len(sample.values) == 13 and len(sample.earnings) == 10


@pytest.mark.parametrize("user_agent", ["", "   "])
def test_no_user_agent_makes_no_request(tmp_path, user_agent, caplog):
    client, session, _time = make_client(tmp_path, user_agent=user_agent)
    with caplog.at_level(logging.WARNING, logger="marketdata.sec"):
        found = client.lookup(["SAMP", "NOPE"], NOW)
    assert "SEC_USER_AGENT is empty" in caplog.text
    assert found == {"SAMP": Unavailable("no_user_agent"),
                                                    "NOPE": Unavailable("no_user_agent")}
    assert session.calls == [] and not (tmp_path / "cache").exists()


def test_unknown_ticker_is_no_cik_and_404_is_no_facts(tmp_path):
    client, session, _time = make_client(tmp_path)
    assert client.lookup(["ZZZZ", "NONE"], NOW) == {"ZZZZ": Unavailable("no_cik"),
                                                    "NONE": Unavailable("no_facts", "0004444444")}
    assert session.urls() == [TICKERS_URL, facts_url("NONE")]


# ---- fair access ----

def test_requests_start_at_least_a_tenth_of_a_second_apart_with_the_headers(tmp_path):
    client, session, time = make_client(tmp_path)
    client.lookup(["SAMP", "FIVE", "FOUR"], NOW)
    starts = [call["at"] for call in session.calls]
    assert len(starts) == 4
    assert all(round(b - a, 9) >= 0.1 for a, b in itertools.pairwise(starts))
    assert len(time.sleeps) == 3
    for call in session.calls:
        assert call["headers"] == {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"}
        assert call["timeout"] == 30 and call["allow_redirects"] is False


def test_spacing_counts_time_already_passed_and_holds_across_lookups(tmp_path):
    client, _session, time = make_client(tmp_path)
    client.lookup(["SAMP"], NOW)
    time.now += 0.04
    client.lookup(["FIVE"], NOW)  # the map is cached: one request, 0.06 s of wait left
    assert time.sleeps[-1] == pytest.approx(0.06)
    time.now += 5
    client.lookup(["FOUR"], NOW)
    assert len(time.sleeps) == 2


@pytest.mark.parametrize("status", [429, 403])
def test_429_or_403_stops_the_lookup_with_no_retry(tmp_path, status, caplog):
    client, session, _time = make_client(tmp_path, {facts_url("FIVE"): FakeResponse(status, "slow down")})
    with caplog.at_level(logging.WARNING, logger="marketdata.sec"):
        found = client.lookup(["SAMP", "FIVE", "FOUR", "ZZZZ", "MISS"], NOW)
    assert isinstance(found["SAMP"], CompanyFacts)
    assert found["FIVE"] == Unavailable("sec_error", CIKS["FIVE"])
    assert [found[s].reason for s in ("FOUR", "ZZZZ", "MISS")] == ["sec_error"] * 3
    assert session.urls() == [TICKERS_URL, facts_url("SAMP"), facts_url("FIVE")]
    assert "rate-limited or blocked" in caplog.text
    # The next lookup asks again (nothing was cached for FIVE).
    session.replies[facts_url("FIVE")] = FakeResponse(text=json.dumps({"facts": {"us-gaap": {}}}))
    assert isinstance(client.lookup(["FIVE"], NOW)["FIVE"], CompanyFacts)


@pytest.mark.parametrize("status", [429, 403])
def test_429_or_403_on_the_ticker_map_is_sec_error_for_all(tmp_path, status):
    client, session, _time = make_client(tmp_path, {TICKERS_URL: FakeResponse(status)})
    assert client.lookup(["SAMP", "FIVE"], NOW) == {"SAMP": Unavailable("sec_error"),
                                                    "FIVE": Unavailable("sec_error")}
    assert session.urls() == [TICKERS_URL]


@pytest.mark.parametrize("failure", [FakeResponse(500, "oops"), requests.ConnectionError("down"),
                                     requests.Timeout("slow"), FakeResponse(text="not json"),
                                     FakeResponse(text="[1, 2]"), FakeResponse(text='{"facts": []}'),
                                     FakeResponse(text='{"facts": {"us-gaap": {"Assets": {"units": {"USD": 5}}}}}'),
                                     FakeResponse(text='{"facts": {"us-gaap": {"Assets": {"units": {"USD": [5]}}}}}'),
                                     FakeResponse(text='{"a": 1e999999999999999999999}'),
                                     FakeResponse(text="[" * 100000 + "]" * 100000),
                                     UnicodeEncodeError("latin-1", "é", 0, 1, "no")])
def test_one_symbol_failure_is_sec_error_for_that_symbol_only(tmp_path, failure, caplog):
    client, session, _time = make_client(tmp_path, {facts_url("FIVE"): failure})
    with caplog.at_level(logging.WARNING, logger="marketdata.sec"):
        found = client.lookup(["FIVE", "SAMP"], NOW)
    assert found["FIVE"] == Unavailable("sec_error", CIKS["FIVE"])
    assert isinstance(found["SAMP"], CompanyFacts)
    assert session.urls() == [TICKERS_URL, facts_url("FIVE"), facts_url("SAMP")]
    assert "CIK0001111111" in caplog.text and USER_AGENT not in caplog.text


@pytest.mark.parametrize("failure", [FakeResponse(500), FakeResponse(404), requests.ConnectionError("down"),
                                     FakeResponse(text="nope"), FakeResponse(text="[]"),
                                     FakeResponse(text='{"0": {"ticker": "A"}}'),
                                     FakeResponse(text='{"0": {"ticker": "A", "cik_str": true}}'),
                                     FakeResponse(text='{"0": {"ticker": 5, "cik_str": 1}}')])
def test_a_ticker_map_failure_is_sec_error_for_every_symbol(tmp_path, failure):
    client, session, _time = make_client(tmp_path, {TICKERS_URL: failure})
    assert client.lookup(["SAMP", "ZZZZ"], NOW) == {"SAMP": Unavailable("sec_error"),
                                                    "ZZZZ": Unavailable("sec_error")}
    assert session.urls() == [TICKERS_URL]


def test_a_header_the_real_library_refuses_is_sec_error(tmp_path):
    """A User-Agent with a newline fails in requests before any network use."""

    class NoNetwork(requests.adapters.BaseAdapter):
        def send(self, *args, **kwargs):
            raise AssertionError("no network in tests")

        def close(self):
            pass

    session = requests.Session()
    session.mount("https://", NoNetwork())
    client = SecClient("Market2027 a@b.c\n", tmp_path / "sec.db", session=session, sleep=lambda s: None)
    assert client.lookup(["SAMP"], NOW) == {"SAMP": Unavailable("sec_error")}


# ---- cache ----

def test_a_second_lookup_within_7_days_makes_no_request(tmp_path):
    client, session, _time = make_client(tmp_path)
    first = client.lookup(["SAMP", "FIVE", "NONE"], NOW)
    session.calls.clear()
    second = client.lookup(["SAMP", "FIVE", "NONE"], NOW + WEEK - timedelta(microseconds=1))
    assert session.calls == [] and second == first
    # A new client on the same file (a later run) reads the same cache.
    other, other_session, _t = make_client(tmp_path)
    assert other.lookup(["SAMP", "FIVE", "NONE"], NOW + timedelta(days=3)) == first
    assert other_session.calls == []


def test_at_exactly_7_days_the_entries_are_fetched_again(tmp_path):
    client, session, _time = make_client(tmp_path)
    client.lookup(["SAMP", "NONE"], NOW)
    session.calls.clear()
    session.replies[facts_url("NONE")] = FakeResponse(text=json.dumps({"facts": {"us-gaap": {}}}))
    found = client.lookup(["SAMP", "NONE"], NOW + WEEK)
    assert session.urls() == [TICKERS_URL, facts_url("SAMP"), facts_url("NONE")]
    assert found["NONE"] == CompanyFacts(CIKS["NONE"], None, {}, ())  # the 404 entry was replaced


def test_new_york_and_utc_clocks_agree_on_freshness(tmp_path):
    from marketdata.calendar import NEW_YORK

    client, session, _time = make_client(tmp_path)
    client.lookup(["SAMP"], NOW)
    session.calls.clear()
    client.lookup(["SAMP"], (NOW + WEEK - timedelta(seconds=1)).astimezone(NEW_YORK))
    assert session.calls == []
    client.lookup(["SAMP"], (NOW + WEEK).astimezone(NEW_YORK))
    assert len(session.calls) == 2


def test_errors_are_not_cached(tmp_path):
    client, session, _time = make_client(tmp_path, {facts_url("FIVE"): [FakeResponse(500), FakeResponse(429),
                                                                FakeResponse(text=fixture("five.json"))]})
    client.lookup(["FIVE"], NOW)
    client.lookup(["FIVE"], NOW)
    found = client.lookup(["FIVE"], NOW)
    assert session.urls() == [TICKERS_URL, facts_url("FIVE"), facts_url("FIVE"), facts_url("FIVE")]
    assert isinstance(found["FIVE"], CompanyFacts)


def test_a_map_error_is_not_cached(tmp_path):
    client, session, _time = make_client(tmp_path)
    session.replies[TICKERS_URL] = [FakeResponse(500), session.replies[TICKERS_URL]]
    client.lookup(["SAMP"], NOW)
    assert isinstance(client.lookup(["SAMP"], NOW)["SAMP"], CompanyFacts)
    assert session.urls() == [TICKERS_URL, TICKERS_URL, facts_url("SAMP")]


def test_goog_and_googl_share_one_request_and_brk_b_uses_the_dash(tmp_path):
    client, session, _time = make_client(tmp_path)
    found = client.lookup(["GOOG", "GOOGL", "BRK.B", "brk.b"], NOW)
    assert found["GOOG"] == found["GOOGL"] and found["GOOG"].cik == "0001652044"
    assert found["BRK.B"].cik == "0001067983" == found["brk.b"].cik
    assert session.urls() == [TICKERS_URL, facts_url("GOOGL"), facts_url("BRK.B")]
    session.calls.clear()
    assert client.lookup(["GOOG"], NOW)["GOOG"] == found["GOOGL"] and session.calls == []


def test_the_cache_holds_only_the_reduced_concepts(tmp_path):
    client, _session, _time = make_client(tmp_path)
    client.lookup(["FIVE"], NOW)
    with sqlite3.connect(tmp_path / "cache" / "sec_cache.db") as conn:
        rows = dict(conn.execute("SELECT key, body FROM sec_cache").fetchall())
        fetched = {row[0] for row in conn.execute("SELECT fetched_at FROM sec_cache")}
    assert fetched == {NOW.isoformat()} and NOW.isoformat().endswith("+00:00")
    assert json.loads(rows["tickers"])["BRK-B"] == "0001067983"
    facts = json.loads(rows["facts:0001111111"])["facts"]
    assert "AccountsPayableCurrent" in fixture("five.json")  # listed in the reply, not in INPUTS
    assert b"AccountsPayableCurrent" not in (tmp_path / "cache" / "sec_cache.db").read_bytes()
    assert b"entityName" not in (tmp_path / "cache" / "sec_cache.db").read_bytes()
    assert set(facts) <= set(sec.CONCEPTS) and "Revenues" in facts
    assert all(set(e) == {"form", "val", "start", "end", "filed"} for entries in facts.values() for e in entries)


def test_a_cached_lookup_equals_the_network_lookup_for_every_fixture(tmp_path):
    symbols = ["SAMP", "FIVE", "FOUR", "MISS"]
    client, _session, _time = make_client(tmp_path)
    fresh = client.lookup(symbols, NOW)
    cached, cached_session, _t = make_client(tmp_path)
    again = cached.lookup(symbols, NOW)
    assert cached_session.calls == [] and again == fresh
    for symbol in symbols:
        assert all(type(v) is Decimal for v in again[symbol].values.values())
        assert all(type(v) is Decimal for v in again[symbol].earnings)


def test_a_failed_cik_is_requested_once_per_lookup_and_not_cached(tmp_path):
    client, session, _time = make_client(tmp_path, {facts_url("GOOGL"): [FakeResponse(500),
                                                                       FakeResponse(text=fixture("five.json"))]})
    found = client.lookup(["GOOG", "GOOGL"], NOW)
    assert found == {"GOOG": Unavailable("sec_error", CIKS["GOOGL"]), "GOOGL": Unavailable("sec_error", CIKS["GOOGL"])}
    assert session.urls() == [TICKERS_URL, facts_url("GOOGL")]
    assert isinstance(client.lookup(["GOOGL"], NOW)["GOOGL"], CompanyFacts)


@pytest.mark.parametrize("body", ["{}", '{"message": "error"}', '{"facts": null}'])
def test_a_companyfacts_reply_without_facts_is_sec_error_and_not_cached(tmp_path, body):
    client, session, _time = make_client(tmp_path, {facts_url("FIVE"): [FakeResponse(text=body),
                                                                      FakeResponse(text=fixture("five.json"))]})
    assert client.lookup(["FIVE"], NOW)["FIVE"] == Unavailable("sec_error", CIKS["FIVE"])
    assert isinstance(client.lookup(["FIVE"], NOW)["FIVE"], CompanyFacts)
    assert session.urls().count(facts_url("FIVE")) == 2


def test_facts_without_us_gaap_are_valid():
    assert sec.reduce({"facts": {"dei": {}}}) == {}


def test_an_empty_ticker_map_is_sec_error_and_not_cached(tmp_path):
    client, session, _time = make_client(tmp_path)
    session.replies[TICKERS_URL] = [FakeResponse(text="{}"), session.replies[TICKERS_URL]]
    assert client.lookup(["SAMP"], NOW) == {"SAMP": Unavailable("sec_error")}
    assert isinstance(client.lookup(["SAMP"], NOW)["SAMP"], CompanyFacts)
    assert session.urls() == [TICKERS_URL, TICKERS_URL, facts_url("SAMP")]


def test_a_cache_file_without_the_table_is_an_empty_cache(tmp_path):
    client, session, _time = make_client(tmp_path)
    client.cache_path.parent.mkdir()
    client.cache_path.write_bytes(b"")
    assert isinstance(client.lookup(["SAMP"], NOW)["SAMP"], CompanyFacts)
    session.calls.clear()
    assert isinstance(client.lookup(["SAMP"], NOW)["SAMP"], CompanyFacts) and session.calls == []


def test_a_cache_file_that_is_not_sqlite_still_raises(tmp_path):
    client, _session, _time = make_client(tmp_path)
    client.cache_path.parent.mkdir()
    client.cache_path.write_bytes(b"not a database, " * 100)
    with pytest.raises(sqlite3.DatabaseError):
        client.lookup(["SAMP"], NOW)
