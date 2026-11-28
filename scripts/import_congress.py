"""Import new House periodic transaction reports once, live, into a congress store.

Run from the repo root:
  venv/bin/python scripts/import_congress.py --db PATH [--limit N]
PATH is the congress store (created if missing); a database holding other tables,
such as a season database, is refused. Never trades and sends no order. See
docs/CONGRESS-DATA.md.
"""
import argparse
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from marketdata.congress.base import CongressDataError
from marketdata.congress.house import HouseClerkSource
from marketdata.congress.importer import import_disclosures
from marketdata.congress.store import CongressStore
from worker import one_line


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Import new House PTRs once into a congress store.")
    parser.add_argument("--db", required=True, help="congress store (SQLite; created if missing)")
    parser.add_argument("--limit", type=_count,
                        help="look only at the N newest filings of the 60-day window, stored or not"
                             " (so at most N PDFs; a repeat run never reaches older ones)")
    return parser.parse_args(argv)


def _count(text):
    try:
        value = int(text)
    except ValueError:
        value = -1
    if value < 0:
        raise argparse.ArgumentTypeError("must be a whole number, 0 or more")
    return value


def _amount(row):
    if row["amount_high"] is None:
        return f"over ${row['amount_low'] - 1:,}"
    return f"${row['amount_low']:,}-${row['amount_high']:,}"


def main(argv=None, out=print, source=None, clock=None):
    """Returns the exit code: 0 ok, 1 errors or blocked, 2 bad store."""
    args = parse_args(argv)
    source = source or HouseClerkSource()
    now = (clock or (lambda: datetime.now(UTC)))()
    store = CongressStore(args.db)
    try:
        store.check()
        summary = import_disclosures(source, store, now, limit=args.limit)
        newest = store.newest_transactions(10)
    except (CongressDataError, sqlite3.Error, OSError) as exc:
        out(one_line(f"error: {exc}"))
        return 2
    counts = ", ".join(f"{count} {status}" for status, count in summary.new_filings.items())
    out(one_line(f"import {source.name}: fetched {summary.fetched} PDFs; new filings: {counts};"
                 f" {summary.new_transactions} new transactions; {summary.conflicts} conflicts;"
                 f" {len(summary.errors)} errors{'; blocked' if summary.blocked else ''}"))
    for error in summary.errors:
        out("  " + one_line(f"error: {error}"))
    out(f"newest stored transactions ({len(newest)}):")
    for row in newest:
        member = " ".join(part for part in (row["first_name"], row["last_name"], row["suffix"]) if part)
        out("  " + one_line(f"{member} ({row['state_district']}) {row['ticker'] or '-'} {row['transaction_type']}"
                            f" traded {row['transaction_date']} filed {row['filing_date']} {_amount(row)}"))
    return 1 if summary.errors or summary.blocked else 0


if __name__ == "__main__":
    sys.exit(main())
