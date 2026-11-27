"""Dry-run one strategy once, now, outside its schedule.

Run from the repo root:
  venv/bin/python scripts/run_strategy.py COMPETITOR --dry-run --db PATH [--season FILE] [--schedule NAME]
  venv/bin/python scripts/run_strategy.py --list --db PATH [--season FILE]
Manual runs are dry runs only (no manual trades): they record the orders without
filling them and change no cash, positions or state. Only the worker trades.
Sends no order to a broker.
"""
import argparse
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.registry import build_registry
from engine.runner import Runner
from engine.season import load_season
from worker import (
    DEFAULT_SEASON,
    SETUP_ERRORS,
    build_llm,
    build_market_data,
    one_line,
    print_registry,
)


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Dry-run one strategy once, now.")
    parser.add_argument("competitor", nargs="?", help="competitor id")
    parser.add_argument("--db", required=True, help="season database (must exist)")
    parser.add_argument("--season", default=str(DEFAULT_SEASON), help="season file")
    parser.add_argument("--schedule", help="schedule name (default: the strategy's first)")
    parser.add_argument("--dry-run", action="store_true",
                        help="record the orders without filling them (required: no manual trades)")
    parser.add_argument("--list", action="store_true", help="list the competitors and exit")
    args = parser.parse_args(argv)
    if not args.list and args.competitor is None:
        parser.error("give a competitor id, or --list")
    if not args.list and not args.dry_run:
        parser.error("manual runs are dry runs only (no manual trades): add --dry-run")
    return args


def _amount(row):
    if row["quantity"] is not None:
        return str(row["quantity"])
    return f"${Decimal(row['notional_cents']).scaleb(-2)}"


def run_command(runner, args, out):
    """Returns the exit code: 0 ok, 1 error or busy, 2 bad request (nothing recorded)."""
    if args.list:
        print_registry(runner.season, runner.db_path, runner.registry, out)
        return 0
    try:
        result = runner.run_now(args.competitor, args.schedule)
    except ValueError as exc:
        out(one_line(f"error: {exc}"))
        return 2
    if result.status == "busy":
        out(one_line(f"{args.competitor} is already running"))
        return 1
    schedule = args.schedule or runner.registry.strategy(args.competitor).schedules[0].name
    out(one_line(f"run {result.run_id} {args.competitor} {schedule} dry run {result.status}"
                 f" {len(result.orders)} orders"))
    for row in result.orders:
        out("  " + one_line(f"{row['seq']} {row['side']} {row['symbol']} {_amount(row)}"
                            f" {row['status']} {row['reject_reason'] or ''}"))
    for row in result.rejections:
        out("  " + one_line(f"rejected {row['seq']} {row['reason']} {row['item']}"))
    if result.error:
        out(one_line(f"error: {result.error}"))
    return 0 if result.status == "ok" else 1


def main(argv=None, out=print):
    args = parse_args(argv)
    if not Path(args.db).is_file():
        out(one_line(f"error: no database at {args.db}"))
        return 2

    def clock():
        return datetime.now(UTC)

    try:
        season = load_season(args.season)
        registry = build_registry(season)
        market_data = build_market_data(clock, out) if not args.list else None
        llm = build_llm(args.db, clock) if not args.list else None
        runner = Runner(args.db, season, registry, market_data, clock, llm)
    except SETUP_ERRORS as exc:
        out(one_line(f"error: {exc}"))
        return 2
    return run_command(runner, args, out)


if __name__ == "__main__":
    sys.exit(main())
