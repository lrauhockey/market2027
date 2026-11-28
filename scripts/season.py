"""Initialise, reset, report on and snapshot the active season (SEASON in .env: test or real).

Run from the repo root:
  venv/bin/python scripts/season.py init
  venv/bin/python scripts/season.py reset
  venv/bin/python scripts/season.py report [--db PATH [--season FILE]]
  venv/bin/python scripts/season.py snapshot [--db PATH [--season FILE]]
reset works on the test season only: it moves the test database and season file
to data/archive/test-<UTC time>.* and initialises a fresh test season. The real
season database is never reset. report changes nothing. snapshot values every
competitor now and stores it (see docs/METRICS.md); it never trades.
"""
import argparse
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from engine import metrics
from engine.ledger import Ledger
from engine.registry import build_registry
from engine.runner import Runner
from engine.season import (
    SeasonRefused,
    init_real_season,
    init_test_season,
    load_season,
    reset_test_season,
    season_paths,
)
from engine.valuation import Valuer
from marketdata.calendar import MarketCalendar
from worker import DEFAULT_SEASON, SETUP_ERRORS, build_market_data, one_line

RECENT = 5


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Initialise, reset, report on or snapshot the active season.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="initialise the active season")
    commands.add_parser("reset", help="archive the test season and start a fresh one")
    report = commands.add_parser("report", help="print each competitor's cash, positions, fills and runs")
    report.add_argument("--db", help="season database (default: the active season's)")
    report.add_argument("--season", help="season file (needs --db; default with --db: config/season.toml)")
    snapshot = commands.add_parser("snapshot", help="value every competitor now and store the snapshot")
    snapshot.add_argument("--db", help="season database (default: the active season's)")
    snapshot.add_argument("--season", help="season file (needs --db; default with --db: config/season.toml)")
    args = parser.parse_args(argv)
    if args.command in ("report", "snapshot") and args.season is not None and args.db is None:
        parser.error("--season needs --db")
    return args


def _init_line(season, season_file, db_path):
    return one_line(f"initialised season {season.name}: database {db_path}, season file {season_file},"
                    f" start {season.start:%Y-%m-%d %H:%M} ET")


def init(name, now, out):
    season_file, db_path = season_paths(name)
    real_file, _real_db = season_paths("real")
    if name == "test":
        season = init_test_season(season_file, db_path, real_file, now)
    else:
        season = init_real_season(db_path, real_file)
    out(_init_line(season, season_file, db_path))
    return 0


def reset(name, now, out):
    if name != "test":
        out("error: reset only works on the test season; the real season database is never reset")
        return 1
    season_file, db_path = season_paths("test")
    real_file, real_db = season_paths("real")
    archive, season = reset_test_season(name, season_file, db_path, real_file, real_db, now)
    out(one_line(f"archived {db_path} to {archive}"))
    out(_init_line(season, season_file, db_path))
    return 0


def report(season, db_path, clock, out):
    """Prints every competitor's cash, positions, recent fills and recent runs. Changes nothing."""
    registry = build_registry(season)
    runner = Runner(db_path, season, registry, None, clock)
    led = Ledger(db_path, season, MarketCalendar(), clock)
    try:
        for entry in registry.entries():
            cid = entry.competitor_id
            state = "implemented" if entry.implemented else "not implemented"
            out(one_line(f"{cid} {state} cash ${led.cash(cid)}"))
            positions = led.positions(cid)
            for p in positions:
                out("  " + one_line(f"position {p['symbol']} {p['asset_class']} {p['quantity']}"
                                    f" cost ${p['cost_basis']}"))
            if not positions:
                out("  no positions")
            fills = led.fills(cid)[-RECENT:][::-1]
            for f in fills:
                out("  " + one_line(f"fill {f['filled_at']} {f['side']} {f['symbol']} {f['quantity']}"
                                    f" @ {f['price']}"))
            if not fills:
                out("  no fills")
            runs = runner.runs(cid, limit=RECENT)
            for r in runs:
                line = (f"run {r['id']} {r['schedule']} {r['slot_at'] or 'manual'} {r['status']}"
                        f" {r['order_count']} orders")
                if r["error"]:
                    line += f" {r['error']}"
                out("  " + one_line(line))
            if not runs:
                out("  no runs")
    finally:
        led.close()
    return 0


def snapshot(valuer, season, out):
    """Takes and prints an on-demand snapshot. Raises ValueError outside the season."""
    result = valuer.snapshot_now()
    at = result.at.isoformat()
    if result.status == "already_done":
        out(one_line(f"snapshot {at} already recorded"))
        return 0
    out(one_line(f"snapshot {at} {result.status}"))
    for row in result.competitors:
        line = (f"{row['competitor_id']} value ${metrics.dollars(row['value_cents'])}"
                f" cash ${metrics.dollars(row['cash_cents'])}")
        if row["stale"]:
            line += " stale"
        out(one_line(line))
    baseline = valuer.baseline()
    if baseline is None or result.spy_price is None:
        out("benchmark SPY not started")
    else:
        value = metrics.dollars(metrics.benchmark_cents(season.starting_cash, result.spy_price, baseline))
        out(one_line(f"benchmark SPY ${value} {metrics.pct(metrics.benchmark_return(result.spy_price, baseline))}%"))
    return 0


def main(argv=None, out=print, clock=None, market_data=None):
    """Exit 0 ok, 1 refused or failed, 2 bad arguments or a missing or mismatched database."""
    args = parse_args(argv)
    clock = clock or (lambda: datetime.now(UTC))
    if args.command in ("report", "snapshot"):
        if args.db is None:
            season_file, db_path = season_paths(config.SEASON)
            missing = f"error: no database at {db_path}: run venv/bin/python scripts/season.py init"
        else:
            season_file, db_path = args.season or DEFAULT_SEASON, args.db
            missing = f"error: no database at {db_path}"
        if not Path(db_path).is_file():
            out(one_line(missing))
            return 2
        try:
            season = load_season(season_file)
            if args.command == "report":
                return report(season, db_path, clock, out)
            valuer = Valuer(db_path, season, market_data or build_market_data(clock, out), clock)
        except SETUP_ERRORS as exc:
            out(one_line(f"error: {exc}"))
            return 2
        except RuntimeError as exc:  # the database schema version does not match this code
            out(one_line(f"error: {exc}"))
            return 1
        try:
            return snapshot(valuer, season, out)
        except (ValueError, sqlite3.Error) as exc:  # outside the season, or the database failed (locked)
            out(one_line(f"error: {exc}"))
            return 1
    command = init if args.command == "init" else reset
    try:
        return command(config.SEASON, clock(), out)
    except (SeasonRefused, *SETUP_ERRORS) as exc:
        out(one_line(f"error: {exc}"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
