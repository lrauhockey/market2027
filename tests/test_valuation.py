"""Valuation snapshots: schedule, prices, the 15-minute rule, the benchmark baseline and the command."""
import dataclasses
import sqlite3
import subprocess
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

import config
from engine.ledger import Ledger, OrderRequest
from engine.metrics import series
from engine.season import init_season, load_season
from engine.valuation import Valuer, baseline_day, valuation_slots
from marketdata.calendar import NEW_YORK, MarketCalendar
from scripts import season as season_cmd
from tests.runner_fakes import (
    ROOT,
    SEASON,
    TABLES,
    A,
    B,
    FakeClock,
    Market,
    bar,
    dump,
    make_db,
    quote,
)

D = Decimal
C = "ai-claude-crypto"
SPY_BAR = {"SPY": [bar(date(2027, 1, 4), "500.00")]}


def ny(*args, **kwargs):
    return datetime(*args, tzinfo=NEW_YORK, **kwargs)


def utc(*args):
    return datetime(*args, tzinfo=UTC)


def rows(db, sql, params=()):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def setup(tmp_path, now=None, season=SEASON, market=None):
    db = make_db(tmp_path, season)
    clock = FakeClock(now or ny(2027, 1, 4, 10, 0))
    market = market or Market(bars=dict(SPY_BAR))
    return db, clock, market, Valuer(db, season, market, clock)


def buy(db, clock, competitor, symbol, quantity, price, asset_class="stock", season=SEASON):
    led = Ledger(db, season, MarketCalendar(), clock)
    try:
        result = led.submit(OrderRequest(competitor, f"{competitor}-{symbol}-{clock.now.isoformat()}", symbol,
                                         asset_class, "buy", quantity=quantity),
                            quote(symbol, price, clock.now, asset_class))
    finally:
        led.close()
    assert result.status == "filled"
    return result


def take(valuer, clock, market, at, quotes, late=timedelta(minutes=1)):
    """Snapshot slot `at` with these quotes, `late` after it. quotes: {(symbol, class): price or Quote}."""
    clock.now = at + late
    market.quotes = {k: v if not isinstance(v, str) else quote(k[0], v, clock.now, k[1]) for k, v in quotes.items()}
    return valuer.snapshot_slot(at)


def prices(db, valuation_id):
    return {(s, ac): (D(p), source, stale) for s, ac, p, source, stale in rows(
        db, "SELECT symbol, asset_class, price, source, stale FROM valuation_prices WHERE valuation_id = ?",
        (valuation_id,))}


def competitor_row(db, valuation_id, competitor):
    return rows(db, "SELECT cash_cents, positions_value_cents, value_cents, position_count, stale"
                    " FROM valuation_competitors WHERE valuation_id = ? AND competitor_id = ?",
                (valuation_id, competitor))[0]


# ---- setup ----

def test_valuer_needs_an_existing_database(tmp_path):
    with pytest.raises(FileNotFoundError):
        Valuer(tmp_path / "none.db", SEASON, Market(), FakeClock(ny(2027, 1, 4, 10)))
    assert not (tmp_path / "none.db").exists()


def test_valuer_refuses_a_mismatched_database_and_creates_nothing(tmp_path):
    db = tmp_path / "dev.db"
    init_season(db, load_season(ROOT / "config" / "season-dev.toml"))
    with pytest.raises(ValueError, match="has no competitor 'ai-claude-stocks'"):
        Valuer(db, SEASON, Market(), FakeClock(ny(2027, 1, 4, 10)))
    names = {r[0] for r in rows(db, "SELECT name FROM sqlite_master")}
    assert "valuations" not in names


def test_valuer_creates_tables_and_leaves_user_version(tmp_path):
    db = make_db(tmp_path)
    before = rows(db, "PRAGMA user_version")
    Valuer(db, SEASON, Market(), FakeClock(ny(2027, 1, 4, 10)))
    Valuer(db, SEASON, Market(), FakeClock(ny(2027, 1, 4, 10)))  # again: no reset needed
    names = {r[0] for r in rows(db, "SELECT name FROM sqlite_master")}
    assert {"valuations", "valuation_competitors", "valuation_prices", "benchmark"} <= names
    assert rows(db, "PRAGMA user_version") == before


def test_valuer_refuses_a_schema_version_mismatch(tmp_path):
    db = make_db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(RuntimeError, match="schema version is 99"):
        Valuer(db, SEASON, Market(), FakeClock(ny(2027, 1, 4, 10)))


# ---- schedule ----

def day_slots(season, day):
    start = datetime.combine(day, datetime.min.time(), tzinfo=NEW_YORK)
    return valuation_slots(season, start, start + timedelta(days=1, hours=1))


@pytest.mark.parametrize("day", [date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 28), date(2026, 11, 29),
                                 date(2027, 11, 26), date(2027, 3, 14), date(2027, 11, 7)])
def test_every_day_has_one_16_00_snapshot(tmp_path, day):
    season = dataclasses.replace(SEASON, start=ny(2026, 11, 20, 9, 30))
    at = datetime.combine(day, datetime.min.time().replace(hour=16), tzinfo=NEW_YORK).astimezone(UTC)
    assert [s for s in day_slots(season, day) if s.astimezone(NEW_YORK).date() == day] == [at]
    db, clock, market, valuer = setup(tmp_path, season=season)
    result = take(valuer, clock, market, at, {("SPY", "stock"): "500.00"})
    assert result.status == "ok"
    assert rows(db, "SELECT at, trigger, status FROM valuations") == [(at.isoformat(), "schedule", "ok")]


def test_real_season_last_slot_is_the_end(tmp_path):
    end = ny(2027, 12, 31, 16, 0)
    assert valuation_slots(SEASON, ny(2027, 12, 30, 0, 0), ny(2028, 1, 2, 0, 0)) == [
        ny(2027, 12, 30, 16).astimezone(UTC), end.astimezone(UTC)]
    _db, clock, market, valuer = setup(tmp_path)
    assert take(valuer, clock, market, end, {("SPY", "stock"): "600.00"}).status == "ok"


def test_season_ending_off_16_00_has_its_end_as_final_slot():
    season = dataclasses.replace(SEASON, start=ny(2027, 1, 1, 9, 0), end=ny(2027, 1, 4, 9, 30))
    assert valuation_slots(season, ny(2026, 12, 1), ny(2027, 2, 1)) == [
        ny(2027, 1, d, 16).astimezone(UTC) for d in (1, 2, 3)] + [ny(2027, 1, 4, 9, 30).astimezone(UTC)]


def test_no_slot_before_season_start():
    season = dataclasses.replace(SEASON, start=ny(2026, 11, 27, 14, 0))
    assert valuation_slots(season, ny(2026, 11, 1), ny(2026, 11, 29))[0] == ny(2026, 11, 27, 16).astimezone(UTC)
    season = dataclasses.replace(SEASON, start=ny(2026, 11, 27, 16, 30))
    assert valuation_slots(season, ny(2026, 11, 1), ny(2026, 11, 29)) == [ny(2026, 11, 28, 16).astimezone(UTC)]
    assert valuation_slots(SEASON, ny(2026, 11, 1), ny(2027, 1, 4, 16)) == []


def test_slots_in_the_repeated_hour_match_utc_bounds():
    season = dataclasses.replace(SEASON, start=ny(2027, 11, 1, 9, 30))
    for fold in (0, 1):
        start = ny(2027, 11, 7, 1, 30, fold=fold)
        end = ny(2027, 11, 8, 1, 30, fold=fold)
        assert valuation_slots(season, start, end) == valuation_slots(
            season, start.astimezone(UTC), end.astimezone(UTC))


# ---- idempotence and the 15-minute rule ----

def test_scheduled_snapshot_twice_stores_one_row(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    at = ny(2027, 1, 4, 16)
    assert take(valuer, clock, market, at, {("SPY", "stock"): "505.00"}).status == "ok"
    again = take(valuer, clock, market, at, {("SPY", "stock"): "999.00"})
    assert (again.valuation_id, again.status) == (None, "already_done")
    assert rows(db, "SELECT COUNT(*) FROM valuations") == [(1,)]
    assert rows(db, "SELECT competitor_id, COUNT(*) FROM valuation_competitors GROUP BY competitor_id") == sorted(
        (c.id, 1) for c in SEASON.competitors)


def test_manual_snapshot_twice_in_a_minute_stores_one_row(tmp_path):
    db, clock, market, valuer = setup(tmp_path, now=ny(2027, 1, 5, 11, 7, 3))
    market.quotes = {("SPY", "stock"): quote("SPY", "501.00", clock.now)}
    first = valuer.snapshot_now()
    assert (first.status, first.at) == ("ok", ny(2027, 1, 5, 11, 7).astimezone(UTC))
    clock.now = ny(2027, 1, 5, 11, 7, 59)
    assert valuer.snapshot_now().status == "already_done"
    assert rows(db, "SELECT at, trigger FROM valuations") == [("2027-01-05T16:07:00+00:00", "manual")]


def test_manual_at_16_00_makes_the_scheduled_one_already_done(tmp_path):
    db, clock, market, valuer = setup(tmp_path, now=ny(2027, 1, 5, 16, 0, 30))
    market.quotes = {("SPY", "stock"): quote("SPY", "501.00", clock.now)}
    assert valuer.snapshot_now().status == "ok"
    clock.now = ny(2027, 1, 5, 16, 2)
    assert valuer.snapshot_slot(ny(2027, 1, 5, 16)).status == "already_done"
    assert rows(db, "SELECT trigger FROM valuations") == [("manual",)]


def test_fourteen_minutes_late_values_fifteen_records_missed(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    ok = take(valuer, clock, market, ny(2027, 1, 4, 16), {("SPY", "stock"): "505.00"},
              late=timedelta(minutes=14, seconds=59))
    assert ok.status == "ok"
    market.quote_calls.clear()
    market.bar_calls.clear()
    missed = take(valuer, clock, market, ny(2027, 1, 5, 16), {("SPY", "stock"): "505.00"},
                  late=timedelta(minutes=15))
    assert missed.status == "missed"
    assert market.quote_calls == [] and market.bar_calls == []
    assert rows(db, "SELECT COUNT(*) FROM valuation_competitors WHERE valuation_id = ?", (missed.valuation_id,)) == [
        (0,)]
    assert rows(db, "SELECT COUNT(*) FROM valuation_prices WHERE valuation_id = ?", (missed.valuation_id,)) == [(0,)]
    assert rows(db, "SELECT trigger, status FROM valuations WHERE id = ?", (missed.valuation_id,)) == [
        ("schedule", "missed")]
    clock.now = ny(2027, 1, 5, 16, 20)
    assert valuer.snapshot_slot(ny(2027, 1, 5, 16)).status == "already_done"


@pytest.mark.parametrize("at", [ny(2027, 1, 5, 16), ny(2027, 1, 4, 15, 59), ny(2027, 1, 4, 16, 0, 1),
                                datetime(2027, 1, 4, 16), ny(2027, 1, 3, 16), "2027-01-04T21:00:00+00:00"])
def test_future_or_non_slot_raises_and_records_nothing(tmp_path, at):
    db, _clock, _market, valuer = setup(tmp_path, now=ny(2027, 1, 4, 16, 5))
    with pytest.raises(ValueError):
        valuer.snapshot_slot(at)
    assert rows(db, "SELECT COUNT(*) FROM valuations") == [(0,)]


@pytest.mark.parametrize("now", [ny(2027, 1, 4, 9, 29, 59), ny(2027, 12, 31, 16, 1), ny(2028, 1, 1, 0, 0)])
def test_manual_outside_the_season_raises_and_records_nothing(tmp_path, now):
    db, _clock, market, valuer = setup(tmp_path, now=now)
    with pytest.raises(ValueError, match="outside the season"):
        valuer.snapshot_now()
    assert rows(db, "SELECT COUNT(*) FROM valuations") == [(0,)]
    assert market.quote_calls == []


def test_manual_at_season_bounds_is_allowed(tmp_path):
    _db, clock, market, valuer = setup(tmp_path, now=ny(2027, 1, 4, 9, 30, 40))
    assert valuer.snapshot_now().status == "stale"  # no SPY quote
    clock.now = ny(2027, 12, 31, 16, 0, 59)
    assert valuer.snapshot_now().status == "stale"
    assert market.quote_calls


def test_snapshot_slot_in_utc_or_new_york_is_one_slot(tmp_path):
    _db, clock, market, valuer = setup(tmp_path)
    take(valuer, clock, market, ny(2027, 1, 4, 16), {("SPY", "stock"): "505.00"})
    assert valuer.snapshot_slot(utc(2027, 1, 4, 21)).status == "already_done"


# ---- prices ----

def held_then(tmp_path, bad, cls="stock"):
    """A holds XYZ (or C holds crypto XYZ); one good snapshot, then one with quote `bad` for XYZ."""
    db, clock, market, valuer = setup(tmp_path)
    who = A if cls == "stock" else C
    buy(db, clock, who, "XYZ", 10, "100.00", cls)
    take(valuer, clock, market, ny(2027, 1, 4, 16), {("XYZ", cls): "110.00", ("SPY", "stock"): "505.00"})
    quotes = {("SPY", "stock"): "506.00"}
    if bad is not None:
        quotes[("XYZ", cls)] = bad
    result = take(valuer, clock, market, ny(2027, 1, 5, 16), quotes)
    return db, result, who


NOW = ny(2027, 1, 5, 16, 1)
BAD = {
    "absent": None,
    "zero": quote("XYZ", D(0), NOW),
    "negative": quote("XYZ", "-1.00", NOW),
    "nan": quote("XYZ", D("NaN"), NOW),
    "infinite": quote("XYZ", D("Infinity"), NOW),
    "float": quote("XYZ", 120.0, NOW),
    "bool": quote("XYZ", True, NOW),
    "naive": quote("XYZ", "120.00", datetime(2027, 1, 5, 21, 1)),
    "wrong symbol": quote("XYZW", "120.00", NOW),
    "wrong class": quote("XYZ", "120.00", NOW, "crypto"),
}


@pytest.mark.parametrize("name", list(BAD))
def test_bad_quote_uses_last_good_price(tmp_path, name):
    db, result, _who = held_then(tmp_path, BAD[name])
    assert result.status == "stale"
    assert prices(db, result.valuation_id)[("XYZ", "stock")] == (D("110.00"), "last_good", 1)
    assert prices(db, result.valuation_id)[("SPY", "stock")] == (D("506.00"), "quote", 0)
    assert competitor_row(db, result.valuation_id, A) == (9899950, 110000, 10009950, 1, 1)
    assert competitor_row(db, result.valuation_id, B)[4] == 0
    assert rows(db, "SELECT quote_at FROM valuation_prices WHERE valuation_id = ? AND symbol = 'XYZ'",
                (result.valuation_id,)) == [(None,)]


@pytest.mark.parametrize("name", list(BAD))
def test_bad_spy_quote_carries_spy_over(tmp_path, name):
    db, clock, market, valuer = setup(tmp_path)
    take(valuer, clock, market, ny(2027, 1, 4, 16), {("SPY", "stock"): "505.00"})
    bad = BAD[name]
    if bad is not None:
        bad = dataclasses.replace(bad, symbol="SPYW" if name == "wrong symbol" else "SPY")
    result = take(valuer, clock, market, ny(2027, 1, 5, 16), {} if bad is None else {("SPY", "stock"): bad})
    assert result.status == "stale"
    assert result.spy_price == D("505.00")
    assert prices(db, result.valuation_id) == {("SPY", "stock"): (D("505.00"), "last_good", 1)}


def test_spy_with_no_price_at_all_has_no_row(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    result = take(valuer, clock, market, ny(2027, 1, 4, 16), {})
    assert result.status == "stale" and result.spy_price is None
    assert prices(db, result.valuation_id) == {}
    assert series(db, SEASON)["benchmark"] == []


def test_market_data_error_carries_over_only_that_class(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    buy(db, clock, A, "XYZ", 10, "100.00")
    buy(db, clock, C, "BTC", D("0.5"), "40000.00", "crypto")
    take(valuer, clock, market, ny(2027, 1, 4, 16), {("XYZ", "stock"): "110.00", ("SPY", "stock"): "505.00",
                                                     ("BTC", "crypto"): "42000.00"})
    market.failing.add("crypto")
    result = take(valuer, clock, market, ny(2027, 1, 5, 16), {("XYZ", "stock"): "111.00",
                                                              ("SPY", "stock"): "506.00",
                                                              ("BTC", "crypto"): "43000.00"})
    assert prices(db, result.valuation_id) == {
        ("BTC", "crypto"): (D("42000.00"), "last_good", 1),
        ("SPY", "stock"): (D("506.00"), "quote", 0),
        ("XYZ", "stock"): (D("111.00"), "quote", 0),
    }
    assert competitor_row(db, result.valuation_id, C)[4] == 1
    assert competitor_row(db, result.valuation_id, A)[4] == 0
    assert result.status == "stale"


def test_one_quotes_call_per_asset_class(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    buy(db, clock, A, "XYZ", 10, "100.00")
    buy(db, clock, B, "XYZ", 5, "100.00")
    buy(db, clock, B, "ABC", 5, "10.00")
    buy(db, clock, C, "BTC", D("0.5"), "40000.00", "crypto")
    market.quote_calls.clear()
    take(valuer, clock, market, ny(2027, 1, 4, 16), {})
    assert market.quote_calls == [(("BTC",), "crypto"), (("ABC", "SPY", "XYZ"), "stock")]


def test_never_priced_position_uses_average_cost(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    buy(db, clock, A, "XYZ", 10, "100.00")  # 100.05 with slippage: cost 1000.50
    result = take(valuer, clock, market, ny(2027, 1, 4, 16), {("SPY", "stock"): "505.00"})
    assert prices(db, result.valuation_id)[("XYZ", "stock")] == (D("100.05"), "average_cost", 1)
    assert competitor_row(db, result.valuation_id, A) == (9899950, 100050, 10000000, 1, 1)
    assert result.status == "stale"


def test_several_holders_at_average_cost_are_each_valued_at_their_own_cost(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    buy(db, clock, C, "BTC/USD", 1, "100.00", "crypto")  # 100.25 with slippage: cost 10025
    buy(db, clock, "ai-openai-crypto", "BTC/USD", 1, "200.00", "crypto")  # 200.50: cost 20050
    result = take(valuer, clock, market, ny(2027, 1, 4, 16), {("SPY", "stock"): "505.00"})
    assert competitor_row(db, result.valuation_id, C) == (9989975, 10025, 10000000, 1, 1)
    assert competitor_row(db, result.valuation_id, "ai-openai-crypto") == (9979950, 20050, 10000000, 1, 1)
    assert prices(db, result.valuation_id)[("BTC/USD", "crypto")] == (D("150.375"), "average_cost", 1)


def test_stock_and_crypto_with_one_symbol_never_share_a_price(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    buy(db, clock, A, "XYZ", 10, "100.00")
    buy(db, clock, C, "XYZ", 1, "5.00", "crypto")
    take(valuer, clock, market, ny(2027, 1, 4, 16), {("XYZ", "stock"): "110.00", ("SPY", "stock"): "505.00"})
    result = take(valuer, clock, market, ny(2027, 1, 5, 16), {("SPY", "stock"): "505.00"})
    found = prices(db, result.valuation_id)
    assert found[("XYZ", "stock")] == (D("110.00"), "last_good", 1)
    assert found[("XYZ", "crypto")] == (D("5.02"), "average_cost", 1)  # never the stock's 110.00
    result = take(valuer, clock, market, ny(2027, 1, 6, 16), {("XYZ", "crypto"): "6.00", ("SPY", "stock"): "505.00"})
    found = prices(db, result.valuation_id)
    assert found[("XYZ", "crypto")] == (D("6.00"), "quote", 0)
    assert found[("XYZ", "stock")] == (D("110.00"), "last_good", 1)


def test_old_stock_quote_on_saturday_is_used_and_not_stale(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    buy(db, clock, A, "XYZ", 10, "100.00")
    thursday = ny(2027, 1, 7, 15, 59, 59)
    result = take(valuer, clock, market, ny(2027, 1, 9, 16), {
        ("XYZ", "stock"): quote("XYZ", "120.00", thursday), ("SPY", "stock"): quote("SPY", "510.00", thursday)})
    assert result.status == "ok"
    assert prices(db, result.valuation_id)[("XYZ", "stock")] == (D("120.00"), "quote", 0)
    assert rows(db, "SELECT quote_at FROM valuation_prices WHERE symbol = 'XYZ'") == [
        (thursday.astimezone(UTC).isoformat(),)]


def test_missed_snapshot_is_not_a_last_good_source(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    buy(db, clock, A, "XYZ", 10, "100.00")
    take(valuer, clock, market, ny(2027, 1, 4, 16), {("XYZ", "stock"): "110.00", ("SPY", "stock"): "505.00"})
    take(valuer, clock, market, ny(2027, 1, 5, 16), {}, late=timedelta(minutes=20))
    result = take(valuer, clock, market, ny(2027, 1, 6, 16), {("SPY", "stock"): "505.00"})
    assert prices(db, result.valuation_id)[("XYZ", "stock")] == (D("110.00"), "last_good", 1)


def test_position_value_rounds_half_up(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    buy(db, clock, C, "ETH", D("0.00000001"), "1000.00", "crypto")
    buy(db, clock, C, "SOL", D("0.5"), "0.01", "crypto")
    result = take(valuer, clock, market, ny(2027, 1, 4, 16), {
        ("ETH", "crypto"): "500000.00", ("SOL", "crypto"): "0.01", ("SPY", "stock"): "505.00"})
    # ETH 0.00000001 * 500000.00 = 0.005 dollars -> 1 cent; SOL 0.5 * 0.01 = 0.005 -> 1 cent.
    assert competitor_row(db, result.valuation_id, C)[1] == 2


def test_other_market_data_exceptions_propagate_and_record_nothing(tmp_path):
    db, clock, market, valuer = setup(tmp_path)

    def broken(symbols, asset_class):
        raise KeyError("bug")

    market.latest_quotes = broken
    clock.now = ny(2027, 1, 4, 16, 1)
    with pytest.raises(KeyError):
        valuer.snapshot_slot(ny(2027, 1, 4, 16))
    assert rows(db, "SELECT COUNT(*) FROM valuations") == [(0,)]


def test_ledger_untouched_by_snapshots(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    buy(db, clock, A, "XYZ", 10, "100.00")
    before = dump(db, TABLES)
    version = rows(db, "PRAGMA user_version")
    take(valuer, clock, market, ny(2027, 1, 4, 16), {("XYZ", "stock"): "110.00", ("SPY", "stock"): "505.00"})
    take(valuer, clock, market, ny(2027, 1, 5, 16), {})
    clock.now = ny(2027, 1, 5, 18, 30)
    assert valuer.snapshot_now().status == "stale"
    assert dump(db, TABLES) == before
    assert rows(db, "PRAGMA user_version") == version


# ---- benchmark baseline ----

def test_baseline_stored_once_from_the_first_open(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    take(valuer, clock, market, ny(2027, 1, 4, 16), {("SPY", "stock"): "505.00"})
    assert market.bar_calls == [(("SPY",), "stock", date(2027, 1, 4), date(2027, 1, 4))]
    stored = rows(db, "SELECT season_start, symbol, day, price FROM benchmark")
    assert stored == [("2027-01-04T14:30:00+00:00", "SPY", "2027-01-04", "500.00")]
    market.bars = {"SPY": [bar(date(2027, 1, 4), "999.00")]}
    take(valuer, clock, market, ny(2027, 1, 5, 16), {("SPY", "stock"): "505.00"})
    assert len(market.bar_calls) == 1
    assert rows(db, "SELECT season_start, symbol, day, price FROM benchmark") == stored
    assert valuer.baseline() == D("500.00")


def test_baseline_not_fetched_before_that_days_open(tmp_path):
    season = dataclasses.replace(SEASON, start=ny(2027, 1, 1, 9, 0))
    db, clock, market, valuer = setup(tmp_path, season=season)
    for day in (1, 2, 3):
        take(valuer, clock, market, ny(2027, 1, day, 16), {("SPY", "stock"): "500.00"})
    clock.now = ny(2027, 1, 4, 9, 29)
    assert valuer.snapshot_now().status == "ok"
    assert market.bar_calls == []
    assert rows(db, "SELECT COUNT(*) FROM benchmark") == [(0,)]
    clock.now = ny(2027, 1, 4, 9, 30)
    valuer.snapshot_now()
    assert len(market.bar_calls) == 1
    assert rows(db, "SELECT day, price FROM benchmark") == [("2027-01-04", "500.00")]


@pytest.mark.parametrize("bars, failing", [
    ({"SPY": [bar(date(2027, 1, 5), "500.00")]}, False),
    ({"SPY": [bar(date(2027, 1, 4), "0")]}, False),
    ({"SPY": [bar(date(2027, 1, 4), "-5.00")]}, False),
    ({"SPY": [bar(date(2027, 1, 4), D("NaN"))]}, False),
    ({"SPY": [bar(date(2027, 1, 4), 500.0)]}, False),
    ({}, False),
    (SPY_BAR, True),
])
def test_bad_baseline_stores_nothing_and_is_retried(tmp_path, bars, failing):
    db, clock, market, valuer = setup(tmp_path, market=Market(bars=bars))
    if failing:
        market.failing.add("bars")
    first = take(valuer, clock, market, ny(2027, 1, 4, 16), {("SPY", "stock"): "505.00"})
    assert first.status == "ok"
    assert rows(db, "SELECT COUNT(*) FROM benchmark") == [(0,)]
    assert series(db, SEASON)["benchmark"] == []
    market.bars = dict(SPY_BAR)
    market.failing.clear()
    take(valuer, clock, market, ny(2027, 1, 5, 16), {("SPY", "stock"): "490.00"})
    assert len(market.bar_calls) == 2
    assert rows(db, "SELECT day, price FROM benchmark") == [("2027-01-04", "500.00")]
    # Snapshots taken before the baseline was stored get benchmark values now.
    assert series(db, SEASON)["benchmark"] == [(ny(2027, 1, 4, 16), D("101000.00")),
                                               (ny(2027, 1, 5, 16), D("98000.00"))]


def test_mid_session_test_season_uses_the_next_open(tmp_path):
    season = dataclasses.replace(SEASON, start=ny(2026, 11, 27, 14, 0))
    assert baseline_day(season, MarketCalendar()) == date(2026, 11, 30)
    assert baseline_day(SEASON, MarketCalendar()) == date(2027, 1, 4)
    market = Market(bars={"SPY": [bar(date(2026, 11, 30), "600.00")]})
    db, clock, market, valuer = setup(tmp_path, season=season, market=market)
    for day in (27, 28, 29):
        take(valuer, clock, market, ny(2026, 11, day, 16), {("SPY", "stock"): "590.00"})
    assert market.bar_calls == []
    take(valuer, clock, market, ny(2026, 11, 30, 16), {("SPY", "stock"): "606.00"})
    assert rows(db, "SELECT season_start, day, price FROM benchmark") == [
        ("2026-11-27T19:00:00+00:00", "2026-11-30", "600.00")]
    assert [v for _at, v in series(db, season)["benchmark"]] == [D("98333.33")] * 3 + [D("101000.00")]


def test_valuer_with_another_season_start_than_the_baseline_raises(tmp_path):
    db, clock, market, valuer = setup(tmp_path)
    take(valuer, clock, market, ny(2027, 1, 4, 16), {("SPY", "stock"): "505.00"})
    other = dataclasses.replace(SEASON, start=ny(2027, 1, 5, 9, 30))
    with pytest.raises(ValueError, match="benchmark of a season starting 2027-01-04T14:30:00"):
        Valuer(db, other, market, clock)


def test_injected_season_values_follow_the_file(tmp_path):
    path = tmp_path / "season.toml"
    text = (ROOT / "config" / "season.toml").read_text()
    path.write_text(text.replace('starting_cash = "100000.00"', 'starting_cash = "25000.00"')
                    .replace("start = 2027-01-04T09:30:00", "start = 2027-01-05T12:00:00"))
    season = load_season(path)
    market = Market(bars={"SPY": [bar(date(2027, 1, 6), "400.00")]})
    db, clock, market, valuer = setup(tmp_path, season=season, market=market)
    take(valuer, clock, market, ny(2027, 1, 5, 16), {("SPY", "stock"): "390.00"})
    take(valuer, clock, market, ny(2027, 1, 6, 16), {("SPY", "stock"): "410.00"})
    assert rows(db, "SELECT day, price FROM benchmark") == [("2027-01-06", "400.00")]
    assert rows(db, "SELECT DISTINCT value_cents FROM valuation_competitors") == [(2500000,)]
    assert [v for _at, v in series(db, season)["benchmark"]] == [D("24375.00"), D("25625.00")]


def test_valuation_and_metrics_never_load_a_season_file():
    result = subprocess.run(["grep", "-rnE", r"load_season|season(-dev)?\.toml", "engine/valuation.py",
                             "engine/metrics.py"], cwd=ROOT, capture_output=True, text=True, check=False)
    assert result.stdout == ""


# ---- the snapshot command ----

@pytest.fixture
def cmd(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    market = Market(bars=dict(SPY_BAR))
    clock = FakeClock(ny(2027, 1, 4, 16, 0, 30))
    monkeypatch.setattr(season_cmd, "season_paths", lambda name: (ROOT / "config" / "season.toml",
                                                                 tmp_path / "active.db"))
    monkeypatch.setattr(config, "SEASON", "test")

    def run(*argv, now=None):
        out = []
        if now is not None:
            clock.now = now
        market.quotes = {k: quote(k[0], p, clock.now, k[1]) for k, p in run.prices.items()}
        code = season_cmd.main(list(argv), out.append, clock, market)
        return code, out

    run.prices = {("SPY", "stock"): "505.00", ("XYZ", "stock"): "110.00"}
    run.db, run.clock, run.market = db, clock, market
    return run


def test_snapshot_command_prints_and_stores(cmd):
    clock = FakeClock(ny(2027, 1, 4, 10, 0))
    buy(cmd.db, clock, A, "XYZ", 100, "100.00")
    code, out = cmd("snapshot", "--db", str(cmd.db))
    assert code == 0
    others = [f"{c.id} value $100000.00 cash $100000.00" for c in SEASON.competitors if c.id != A]
    assert out == ["snapshot 2027-01-04T21:00:00+00:00 ok",
                   f"{A} value $100995.00 cash $89995.00", *others,
                   "benchmark SPY $101000.00 1.00%"]
    assert rows(cmd.db, "SELECT at, trigger FROM valuations") == [("2027-01-04T21:00:00+00:00", "manual")]
    code, out = cmd("snapshot", "--db", str(cmd.db), now=ny(2027, 1, 4, 16, 0, 59))
    assert (code, out) == (0, ["snapshot 2027-01-04T21:00:00+00:00 already recorded"])
    assert rows(cmd.db, "SELECT COUNT(*) FROM valuations") == [(1,)]


def test_snapshot_command_marks_stale_and_not_started(cmd):
    clock = FakeClock(ny(2027, 1, 4, 10, 0))
    buy(cmd.db, clock, A, "XYZ", 100, "100.00")
    cmd.prices = {}
    code, out = cmd("snapshot", "--db", str(cmd.db), "--season", str(ROOT / "config" / "season.toml"))
    assert code == 0
    assert out[0] == "snapshot 2027-01-04T21:00:00+00:00 stale"
    assert out[1] == f"{A} value $100000.00 cash $89995.00 stale"
    assert out[-1] == "benchmark SPY not started"


def test_snapshot_command_before_the_season_exits_1(cmd):
    code, out = cmd("snapshot", "--db", str(cmd.db), now=ny(2027, 1, 4, 9, 0))
    assert code == 1
    assert len(out) == 1 and out[0].startswith("error: ") and "outside the season" in out[0]
    assert rows(cmd.db, "SELECT COUNT(*) FROM valuations") == [(0,)]


def test_snapshot_command_missing_database_exits_2(cmd, tmp_path):
    code, out = cmd("snapshot")
    missing = f"error: no database at {tmp_path / 'active.db'}: run venv/bin/python scripts/season.py init"
    assert (code, out) == (2, [missing])
    code, out = cmd("snapshot", "--db", str(tmp_path / "none.db"))
    assert (code, out) == (2, [f"error: no database at {tmp_path / 'none.db'}"])
    assert not (tmp_path / "none.db").exists() and not (tmp_path / "active.db").exists()


def test_snapshot_command_mismatched_database_exits_2(cmd, tmp_path):
    code, out = cmd("snapshot", "--db", str(cmd.db), "--season", str(ROOT / "config" / "season-dev.toml"))
    assert code == 2 and len(out) == 1 and out[0].startswith("error: database ")
    code, out = cmd("snapshot", "--db", str(cmd.db), "--season", str(tmp_path / "none.toml"))
    assert code == 2 and len(out) == 1 and out[0].startswith("error: ")


def test_snapshot_command_schema_mismatch_exits_1(cmd):
    conn = sqlite3.connect(cmd.db)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    code, out = cmd("snapshot", "--db", str(cmd.db))
    assert code == 1 and out == ["error: database schema version is 99, this code expects 1"]


@pytest.mark.parametrize("argv", [["snapshot", "--season", "config/season.toml"],
                                  ["snapshot", "--at", "2027-01-04T16:00"],
                                  ["snapshot", "--db", "x.db", "--at", "2027-01-04T16:00"]])
def test_snapshot_command_bad_arguments_exit_2(argv):
    with pytest.raises(SystemExit) as exc:
        season_cmd.main(argv, lambda line: None)
    assert exc.value.code == 2


def test_snapshot_command_uses_build_market_data(cmd, monkeypatch, tmp_path):
    seen = []

    def build(clock, out=print):
        out("warning: ALPACA_KEY1 and ALPACA_SECRET1 are not set in .env: every quote will be missing")
        seen.append(clock)
        return cmd.market

    monkeypatch.setattr(season_cmd, "build_market_data", build)
    out = []
    assert season_cmd.main(["snapshot", "--db", str(cmd.db)], out.append, cmd.clock) == 0
    assert seen == [cmd.clock]
    assert out[0].startswith("warning: ALPACA_KEY1")
    assert out[1] == "snapshot 2027-01-04T21:00:00+00:00 stale"


def test_snapshot_command_database_failure_exits_1(cmd):
    season_cmd.main(["snapshot", "--db", str(cmd.db)], lambda line: None, cmd.clock, cmd.market)  # tables exist
    cmd.clock.now = ny(2027, 1, 4, 16, 5)
    blocker = sqlite3.connect(cmd.db, timeout=0)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("engine.ledger.BUSY_TIMEOUT_MS", 50)
            code, out = cmd("snapshot", "--db", str(cmd.db))
    finally:
        blocker.rollback()
        blocker.close()
    assert code == 1
    assert out == ["error: database is locked"]
