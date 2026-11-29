"""Leaderboard measures from the valuation snapshots, the fills and the LLM calls.

Read-only: it creates no table and writes nothing. A database without the
valuation, `runs` or `llm_calls` tables reads as having no rows in them.
Definitions and rounding are in docs/METRICS.md.
"""
from contextlib import closing
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from engine.ledger import connect
from marketdata.calendar import NEW_YORK

PERCENT = Decimal("0.01")


def pct(value):
    """A percentage rounded to 2 places, half up (away from zero)."""
    return value.quantize(PERCENT, ROUND_HALF_UP)


def dollars(cents):
    return Decimal(cents).scaleb(-2)


def benchmark_cents(starting_cash, spy_price, baseline):
    """The benchmark's value in cents: starting cash grown like SPY since the baseline."""
    return int((Decimal(starting_cash) * spy_price / baseline * 100).to_integral_value(ROUND_HALF_UP))


def benchmark_return(spy_price, baseline):
    """The benchmark's unrounded return %."""
    return (spy_price / baseline - 1) * 100


def max_drawdown(values):
    """The largest fall from a running peak, as an unrounded positive %; 0 when it never falls."""
    peak = values[0]
    worst = Decimal(0)
    for value in values:
        peak = max(peak, value)
        worst = max(worst, Decimal(peak - value) / peak * 100)
    return worst


def _read(db_path, season):
    """Everything the measures need, from one read transaction."""
    if not Path(db_path).is_file():
        raise FileNotFoundError(f"no season database at {db_path}")
    with closing(connect(db_path)) as conn:
        conn.execute("BEGIN")
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            start_cents = dict(conn.execute("SELECT id, starting_cash_cents FROM competitors").fetchall())
            for c in season.competitors:
                if c.id not in start_cents:
                    raise ValueError(f"database {db_path} has no competitor {c.id!r}; check --db and --season")
            baseline = None
            if "benchmark" in tables:
                row = conn.execute("SELECT season_start, price FROM benchmark").fetchone()
                if row is not None:
                    season_start = season.start.astimezone(UTC).isoformat()
                    if row[0] != season_start:
                        raise ValueError(
                            f"database {db_path} holds the benchmark of a season starting {row[0]},"
                            f" not {season_start}; check --db and --season"
                        )
                    baseline = Decimal(row[1])
            valuations, rows, spy = [], [], {}
            if {"valuations", "valuation_competitors", "valuation_prices"} <= tables:
                valuations = conn.execute(
                    "SELECT id, at, status FROM valuations WHERE status != 'missed' ORDER BY at"
                ).fetchall()
                rows = conn.execute(
                    "SELECT c.valuation_id, c.competitor_id, c.value_cents, c.position_count, c.stale"
                    " FROM valuation_competitors c JOIN valuations v ON v.id = c.valuation_id"
                    " WHERE v.status != 'missed' ORDER BY v.at"
                ).fetchall()
                # The benchmark uses a market price only, never a holder's average cost.
                spy = {vid: Decimal(price) for vid, price in conn.execute(
                    "SELECT valuation_id, price FROM valuation_prices WHERE symbol = 'SPY'"
                    " AND asset_class = 'stock' AND source != 'average_cost'"
                )}
            # Closed trades: stock and crypto sells, option buys to close and settlement option legs.
            sells = conn.execute(
                "SELECT competitor_id, realized_pnl_cents FROM fills WHERE realized_pnl_cents IS NOT NULL"
            ).fetchall()
            calls = []
            if {"llm_calls", "runs"} <= tables:
                # Only calls of scheduled runs: manual dry runs and calls with no run are not counted.
                calls = conn.execute(
                    "SELECT c.competitor_id, c.input_tokens, c.output_tokens, c.cost_usd FROM llm_calls c"
                    " JOIN runs r ON c.run_id = CAST(r.id AS TEXT) AND r.competitor_id = c.competitor_id"
                    " WHERE r.trigger = 'schedule'"
                ).fetchall()
        finally:
            conn.execute("ROLLBACK")
    return {
        "start_cents": start_cents, "baseline": baseline, "valuations": valuations, "rows": rows,
        "spy": spy, "sells": sells, "calls": calls,
    }


def _benchmark_series(data, season):
    """[(valuation id, at, cents, spy price)] for valuations with a SPY price, once a baseline exists."""
    baseline = data["baseline"]
    if baseline is None:
        return []
    return [(vid, datetime.fromisoformat(at), benchmark_cents(season.starting_cash, data["spy"][vid], baseline),
             data["spy"][vid]) for vid, at, _status in data["valuations"] if vid in data["spy"]]


def _competitor_series(data, competitor_id):
    """[(valuation id, at, value cents, position count, stale)] in time order."""
    when = {vid: datetime.fromisoformat(at) for vid, at, _status in data["valuations"]}
    return [(vid, when[vid], value, count, bool(stale))
            for vid, cid, value, count, stale in data["rows"] if cid == competitor_id]


def leaderboard(db_path, season):
    """The PLAN section 5 measures for every season competitor and the benchmark."""
    data = _read(db_path, season)
    baseline = data["baseline"]
    newest = data["valuations"][-1] if data["valuations"] else None
    bench = _benchmark_series(data, season)
    benchmark = {"value": None, "return_pct": None, "max_drawdown_pct": None}
    if bench:
        start = int(season.starting_cash * 100)
        _vid, _at, cents, spy_price = bench[-1]
        benchmark = {
            "value": dollars(cents),
            "return_pct": pct(benchmark_return(spy_price, baseline)),
            "max_drawdown_pct": pct(max_drawdown([start] + [b[2] for b in bench])),
        }

    competitors = []
    for index, c in enumerate(season.competitors):
        start = data["start_cents"][c.id]
        series = _competitor_series(data, c.id)
        value, stale, vs = start, False, None
        if series:
            vid, _at, value, _count, stale = series[-1]
        exact = Decimal(value - start) / start * 100
        if series and baseline is not None and vid in data["spy"]:
            vs = pct(exact - benchmark_return(data["spy"][vid], baseline))
        sells = [pnl for cid, pnl in data["sells"] if cid == c.id]
        wins = sum(1 for pnl in sells if pnl > 0)
        calls = [call for call in data["calls"] if call[0] == c.id]
        competitors.append((-exact, index, {
            "competitor_id": c.id,
            "name": c.name,
            "market": c.market,
            "value": dollars(value),
            "return_pct": pct(exact),
            "vs_benchmark_pct": vs,
            "max_drawdown_pct": pct(max_drawdown([start] + [s[2] for s in series])),
            "closed_trades": len(sells),
            "wins": wins,
            "win_rate_pct": pct(Decimal(wins) / len(sells) * 100) if sells else None,
            "days_in_market": len({at.astimezone(NEW_YORK).date() for _v, at, _val, count, _s in series
                                   if count > 0}),
            "input_tokens": sum(call[1] for call in calls),
            "output_tokens": sum(call[2] for call in calls),
            "ai_cost_usd": sum((Decimal(call[3]) for call in calls if call[3] is not None), Decimal(0)),
            "unpriced_calls": sum(1 for call in calls if call[3] is None),
            "stale": stale,
        }))
    competitors.sort(key=lambda item: item[:2])
    return {
        "as_of": None if newest is None else datetime.fromisoformat(newest[1]),
        "stale": newest is not None and newest[2] == "stale",
        "benchmark": benchmark,
        "competitors": [item[2] for item in competitors],
    }


def series(db_path, season):
    """Value history: {"competitors": {id: [(at, value, stale)]}, "benchmark": [(at, value)]}."""
    data = _read(db_path, season)
    return {
        "competitors": {
            c.id: [(at, dollars(value), stale) for _v, at, value, _count, stale in _competitor_series(data, c.id)]
            for c in season.competitors
        },
        "benchmark": [(at, dollars(cents)) for _v, at, cents, _spy in _benchmark_series(data, season)],
    }
