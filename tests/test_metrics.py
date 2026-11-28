"""Leaderboard measures against hand-calculated fixtures."""
import dataclasses
import sqlite3
from datetime import date, datetime
from decimal import Decimal

import pytest

from engine.ledger import Ledger, OrderRequest
from engine.metrics import leaderboard, series
from engine.runner import SCHEMA as RUNNER_SCHEMA
from engine.valuation import Valuer
from llm.usage import UsageStore
from marketdata.calendar import NEW_YORK
from tests.runner_fakes import SEASON, A, B, FakeClock, Market, bar, make_db, quote

D = Decimal


def ny(*args):
    return datetime(*args, tzinfo=NEW_YORK)


def by_id(board):
    return {c["competitor_id"]: c for c in board["competitors"]}


class Fixture:
    """Season starting cash 100000.00, 5 bps stock slippage, SPY baseline open 500.00 on 2027-01-04."""

    def __init__(self, tmp_path, season=SEASON):
        self.season = season
        self.db = make_db(tmp_path, season)
        self.clock = FakeClock(ny(2027, 1, 4, 10, 0))
        self.market = Market(bars={"SPY": [bar(date(2027, 1, 4), "500.00")]})
        self.ledger = Ledger(self.db, season, self.market.calendar, self.clock)
        self.valuer = Valuer(self.db, season, self.market, self.clock)

    def trade(self, key, side, symbol, quantity, price, at):
        self.clock.now = at
        return self.ledger.submit(OrderRequest(A, key, symbol, "stock", side, quantity=quantity),
                                  quote(symbol, price, at))

    def snapshot(self, at, prices):
        self.clock.now = at.replace(minute=1)
        self.market.quotes = {(s, "stock"): quote(s, p, self.clock.now) for s, p in prices.items()}
        return self.valuer.snapshot_slot(at)

    def close(self):
        self.ledger.close()


@pytest.fixture
def fx(tmp_path):
    f = Fixture(tmp_path)
    yield f
    f.close()


def test_hand_calculated_season(fx):
    buy = fx.trade("a1", "buy", "XYZ", 100, "100.00", ny(2027, 1, 4, 10, 0))
    assert buy.status == "filled"
    assert fx.ledger.cash(A) == D("89995.00")

    first = fx.snapshot(ny(2027, 1, 4, 16, 0), {"XYZ": "110.00", "SPY": "505.00"})
    assert first.status == "ok"
    board = leaderboard(fx.db, SEASON)
    a = by_id(board)[A]
    assert a["value"] == D("100995.00")
    assert board["benchmark"]["value"] == D("101000.00")
    assert a["return_pct"] == D("1.00")
    assert a["vs_benchmark_pct"] == D("-0.01")  # 0.995 - 1.000, rounded half up away from zero

    second = fx.snapshot(ny(2027, 1, 5, 16, 0), {"SPY": "490.00"})
    assert second.status == "stale"
    a = by_id(leaderboard(fx.db, SEASON))[A]
    assert a["value"] == D("100995.00")  # last good 110.00
    assert a["stale"] is True
    assert leaderboard(fx.db, SEASON)["stale"] is True

    assert fx.snapshot(ny(2027, 1, 6, 16, 0), {"XYZ": "90.00", "SPY": "500.00"}).status == "ok"
    assert by_id(leaderboard(fx.db, SEASON))[A]["value"] == D("98995.00")

    sell = fx.trade("a2", "sell", "XYZ", 100, "95.00", ny(2027, 1, 7, 10, 0))
    assert (sell.gross_cents, sell.realized_pnl_cents) == (949525, -50975)
    assert fx.ledger.cash(A) == D("99490.25")
    assert fx.snapshot(ny(2027, 1, 7, 16, 0), {"SPY": "510.00"}).status == "ok"

    board = leaderboard(fx.db, SEASON)
    assert board["as_of"] == ny(2027, 1, 7, 16, 0)
    assert board["stale"] is False
    assert board["benchmark"] == {"value": D("102000.00"), "return_pct": D("2.00"), "max_drawdown_pct": D("2.97")}
    a, b = by_id(board)[A], by_id(board)[B]
    assert {k: a[k] for k in ("value", "return_pct", "vs_benchmark_pct", "max_drawdown_pct", "closed_trades",
                              "wins", "win_rate_pct", "days_in_market", "stale")} == {
        "value": D("99490.25"), "return_pct": D("-0.51"), "vs_benchmark_pct": D("-2.51"),
        "max_drawdown_pct": D("1.98"), "closed_trades": 1, "wins": 0, "win_rate_pct": D("0.00"),
        "days_in_market": 3, "stale": False,
    }
    assert {k: b[k] for k in ("value", "return_pct", "vs_benchmark_pct", "max_drawdown_pct", "closed_trades",
                              "wins", "win_rate_pct", "days_in_market", "input_tokens", "output_tokens",
                              "ai_cost_usd", "unpriced_calls")} == {
        "value": D("100000.00"), "return_pct": D("0.00"), "vs_benchmark_pct": D("-2.00"),
        "max_drawdown_pct": D("0.00"), "closed_trades": 0, "wins": 0, "win_rate_pct": None,
        "days_in_market": 0, "input_tokens": 0, "output_tokens": 0, "ai_cost_usd": D("0"), "unpriced_calls": 0,
    }
    assert (a["name"], a["market"]) == ("AI portfolio, Claude", "stocks")
    ids = [c["competitor_id"] for c in board["competitors"]]
    assert ids.index(B) < ids.index(A)
    assert ids[-1] == A  # everyone else is at 0.00, in season order
    assert ids[:-1] == [c.id for c in SEASON.competitors if c.id != A]

    history = series(fx.db, SEASON)
    assert history["competitors"][A] == [
        (ny(2027, 1, 4, 16, 0), D("100995.00"), False), (ny(2027, 1, 5, 16, 0), D("100995.00"), True),
        (ny(2027, 1, 6, 16, 0), D("98995.00"), False), (ny(2027, 1, 7, 16, 0), D("99490.25"), False),
    ]
    assert [v for _at, v in history["benchmark"]] == [D("101000.00"), D("98000.00"), D("100000.00"),
                                                      D("102000.00")]


def test_win_rate_and_trims(fx):
    fx.trade("a1", "buy", "XYZ", 100, "100.00", ny(2027, 1, 4, 10, 0))
    fx.trade("a2", "sell", "XYZ", 40, "120.00", ny(2027, 1, 4, 11, 0))  # a trim is a closed trade
    fx.trade("a3", "sell", "XYZ", 60, "90.00", ny(2027, 1, 4, 12, 0))
    a = by_id(leaderboard(fx.db, SEASON))[A]
    assert (a["closed_trades"], a["wins"], a["win_rate_pct"]) == (2, 1, D("50.00"))


def test_no_snapshots_reads_starting_cash(fx):
    board = leaderboard(fx.db, SEASON)
    assert board["as_of"] is None and board["stale"] is False
    assert board["benchmark"] == {"value": None, "return_pct": None, "max_drawdown_pct": None}
    for c in board["competitors"]:
        assert (c["value"], c["return_pct"], c["vs_benchmark_pct"], c["max_drawdown_pct"]) == (
            D("100000.00"), D("0.00"), None, D("0.00"))
    assert [c["competitor_id"] for c in board["competitors"]] == [c.id for c in SEASON.competitors]


def test_newest_snapshot_without_spy_has_no_vs_benchmark(fx):
    fx.snapshot(ny(2027, 1, 4, 16, 0), {"SPY": "505.00"})
    board = leaderboard(fx.db, SEASON)
    assert by_id(board)[B]["vs_benchmark_pct"] == D("-1.00")
    fx.market.failing.add("stock")
    fx.clock.now = ny(2027, 1, 5, 16, 1)
    assert fx.valuer.snapshot_slot(ny(2027, 1, 5, 16, 0)).status == "stale"
    board = leaderboard(fx.db, SEASON)
    # SPY carried over from the last good price: the benchmark still has a value.
    assert by_id(board)[B]["vs_benchmark_pct"] == D("-1.00")
    assert board["benchmark"]["value"] == D("101000.00")


def test_benchmark_ignores_an_average_cost_spy_price(tmp_path):
    f = Fixture(tmp_path)
    try:
        f.trade("a1", "buy", "SPY", 10, "500.00", ny(2027, 1, 4, 10, 0))
        f.market.failing.add("stock")
        f.clock.now = ny(2027, 1, 4, 16, 1)
        result = f.valuer.snapshot_slot(ny(2027, 1, 4, 16, 0))
        assert result.status == "stale" and result.spy_price is None
        board = leaderboard(f.db, SEASON)
        assert board["benchmark"]["value"] is None
        assert by_id(board)[B]["vs_benchmark_pct"] is None
        assert by_id(board)[A]["value"] == D("100000.00")  # SPY at its average cost
    finally:
        f.close()


def test_ai_cost_counts_scheduled_runs_only(fx):
    conn = sqlite3.connect(fx.db)
    for sql in RUNNER_SCHEMA:
        conn.execute(sql)
    conn.execute("INSERT INTO runs (id, competitor_id, schedule, slot_at, trigger, dry_run, status, created_at)"
                 " VALUES (7, ?, 'd', '2027-01-04T14:45:00+00:00', 'schedule', 0, 'ok', 'x')", (A,))
    conn.execute("INSERT INTO runs (id, competitor_id, schedule, slot_at, trigger, dry_run, status, created_at)"
                 " VALUES (8, ?, 'd', NULL, 'manual', 1, 'ok', 'x')", (A,))
    conn.commit()
    conn.close()
    usage = UsageStore(fx.db, fx.clock)
    common = {"slot": "claude", "provider": "anthropic", "model": "m", "used_backup": False, "error": None,
              "latency_ms": 1, "system_prompt": "s", "prompt": "p", "reply": None}
    usage.record(competitor_id=A, run_id=7, attempt=1, outcome="ok", input_tokens=1000, output_tokens=200,
                 cost_usd=D("0.0123"), **common)
    usage.record(competitor_id=A, run_id=7, attempt=2, outcome="error", input_tokens=500, output_tokens=0,
                 cost_usd=None, **common)
    usage.record(competitor_id=A, run_id=8, attempt=1, outcome="ok", input_tokens=9000, output_tokens=900,
                 cost_usd=D("1.5"), **common)
    usage.record(competitor_id=A, run_id=None, attempt=1, outcome="ok", input_tokens=7, output_tokens=7,
                 cost_usd=D("2"), **common)
    usage.close()
    a = by_id(leaderboard(fx.db, SEASON))[A]
    assert (a["input_tokens"], a["output_tokens"], a["ai_cost_usd"], a["unpriced_calls"]) == (
        1500, 200, D("0.0123"), 1)


def test_ai_cost_without_llm_calls_table_is_zero(fx):
    a = by_id(leaderboard(fx.db, SEASON))[A]
    assert (a["input_tokens"], a["output_tokens"], a["ai_cost_usd"], a["unpriced_calls"]) == (0, 0, D("0"), 0)


def _tables(db):
    conn = sqlite3.connect(db)
    try:
        return sorted(row[0] for row in conn.execute("SELECT name FROM sqlite_master"))
    finally:
        conn.close()


def test_metrics_are_read_only_on_a_database_without_valuation_tables(tmp_path):
    db = make_db(tmp_path)
    before = _tables(db)
    board = leaderboard(db, SEASON)
    history = series(db, SEASON)
    assert _tables(db) == before
    assert all(c["value"] == D("100000.00") for c in board["competitors"])
    assert history == {"competitors": {c.id: [] for c in SEASON.competitors}, "benchmark": []}


def test_metrics_refuse_a_mismatched_database(tmp_path):
    db = make_db(tmp_path)
    other = dataclasses.replace(SEASON, competitors=SEASON.competitors + (
        dataclasses.replace(SEASON.competitors[0], id="nobody"),))
    with pytest.raises(ValueError, match="no competitor 'nobody'"):
        leaderboard(db, other)
    with pytest.raises(FileNotFoundError):
        leaderboard(tmp_path / "none.db", SEASON)
    assert not (tmp_path / "none.db").exists()


def test_metrics_refuse_a_season_with_another_benchmark_start(fx):
    fx.snapshot(ny(2027, 1, 4, 16, 0), {"SPY": "505.00"})
    other = dataclasses.replace(SEASON, start=ny(2027, 1, 5, 9, 30))
    with pytest.raises(ValueError, match="benchmark of a season starting"):
        leaderboard(fx.db, other)


def test_injected_season_sets_cash_and_baseline(tmp_path):
    season = dataclasses.replace(SEASON, starting_cash=D("50000.00"), start=ny(2027, 1, 5, 9, 30))
    f = Fixture(tmp_path, season)
    try:
        f.market.bars = {"SPY": [bar(date(2027, 1, 4), "400.00"), bar(date(2027, 1, 5), "500.00")]}
        f.snapshot(ny(2027, 1, 5, 16, 0), {"SPY": "510.00"})
        assert f.market.bar_calls == [(("SPY",), "stock", date(2027, 1, 5), date(2027, 1, 5))]
        board = leaderboard(f.db, season)
        assert board["benchmark"]["value"] == D("51000.00")
        assert by_id(board)[A]["value"] == D("50000.00")
        assert by_id(board)[A]["vs_benchmark_pct"] == D("-2.00")
    finally:
        f.close()
