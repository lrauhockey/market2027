"""The congress disclosure store: its own SQLite file, never the season database.

Filings are keyed by (source, doc_id) and transactions by (source, doc_id,
row_number), so two identical rows in one filing stay two transactions. A filing
and its transactions are written in one SQLite transaction. Reading creates no
file; a file without the tables reads as an empty store. A file holding other
tables (a season database) is refused. See docs/CONGRESS-DATA.md "Store".
"""
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from marketdata.congress.base import CongressDataError, Filing

DEFAULT_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "congress.db"
TABLES = ("filings", "transactions")
SCHEMA = (
    ("CREATE TABLE IF NOT EXISTS filings ("
    " source TEXT NOT NULL, doc_id TEXT NOT NULL, chamber TEXT NOT NULL,"
    " first_name TEXT NOT NULL, last_name TEXT NOT NULL, suffix TEXT, state_district TEXT NOT NULL,"
    " filing_date TEXT NOT NULL, year INTEGER NOT NULL,"
    " status TEXT NOT NULL CHECK (status IN ('parsed', 'paper', 'parse_error')),"
    " first_seen_at TEXT NOT NULL,"
    " PRIMARY KEY (source, doc_id))"),
    ("CREATE TABLE IF NOT EXISTS transactions ("
    " source TEXT NOT NULL, doc_id TEXT NOT NULL, row_number INTEGER NOT NULL, owner TEXT,"
    " asset_name TEXT NOT NULL, ticker TEXT, asset_type TEXT NOT NULL, transaction_type TEXT NOT NULL,"
    " transaction_date TEXT NOT NULL, notification_date TEXT NOT NULL,"
    " amount_low INTEGER NOT NULL, amount_high INTEGER, filing_status TEXT NOT NULL, description TEXT,"
    " PRIMARY KEY (source, doc_id, row_number))"),
)
FILING_FIELDS = ("source", "doc_id", "chamber", "first_name", "last_name", "suffix", "state_district",
                 "filing_date", "year")


class CongressStore:
    def __init__(self, path=DEFAULT_PATH):
        self.path = Path(path)

    def check(self):
        """Raises CongressDataError when the file holds other tables. Creates no file."""
        if self.path.exists():
            self._connect().close()

    def filing(self, source, doc_id):
        """The stored Filing, or None."""
        if not self.path.exists():
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(f"SELECT {', '.join(FILING_FIELDS)} FROM filings WHERE source = ? AND doc_id = ?",
                               (source, doc_id)).fetchone()
        if row is None:
            return None
        fields = dict(zip(FILING_FIELDS, row, strict=True))
        return Filing(**{**fields, "filing_date": date.fromisoformat(fields["filing_date"])})

    def add(self, filing, result, first_seen_at):
        """Store a new filing with its result, in one transaction. False when it was already stored."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            added = conn.execute(
                "INSERT INTO filings (source, doc_id, chamber, first_name, last_name, suffix, state_district,"
                " filing_date, year, status, first_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (source, doc_id) DO NOTHING",
                (filing.source, filing.doc_id, filing.chamber, filing.first_name, filing.last_name, filing.suffix,
                 filing.state_district, filing.filing_date.isoformat(), filing.year, result.status,
                 first_seen_at)).rowcount
            if not added:
                return False
            conn.executemany(
                "INSERT INTO transactions (source, doc_id, row_number, owner, asset_name, ticker, asset_type,"
                " transaction_type, transaction_date, notification_date, amount_low, amount_high, filing_status,"
                " description) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(filing.source, filing.doc_id, t.row_number, t.owner, t.asset_name, t.ticker, t.asset_type,
                  t.transaction_type, t.transaction_date.isoformat(), t.notification_date.isoformat(),
                  t.amount_low, t.amount_high, t.filing_status, t.description) for t in result.transactions])
        return True

    def newest_transactions(self, limit=10):
        """Rows of the newest stored transactions with their member, newest filing first."""
        if not self.path.exists():
            return []
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                "SELECT f.first_name, f.last_name, f.suffix, f.state_district, f.filing_date, t.* FROM transactions t"
                " JOIN filings f ON f.source = t.source AND f.doc_id = t.doc_id"
                " ORDER BY f.filing_date DESC, t.transaction_date DESC, t.doc_id, t.row_number LIMIT ?", (limit,))]

    def filing_rows(self):
        """Every stored filing as a dict: the Filing fields (`filing_date` a date), `status` and
        `first_seen_at` (an aware datetime), by (source, doc_id)."""
        if not self.path.exists():
            return []
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            rows = [dict(row) for row in conn.execute(
                f"SELECT {', '.join(FILING_FIELDS)}, status, first_seen_at FROM filings ORDER BY source, doc_id")]
        for row in rows:
            row["filing_date"] = date.fromisoformat(row["filing_date"])
            row["first_seen_at"] = datetime.fromisoformat(row["first_seen_at"])
        return rows

    def transaction_rows(self, keys):
        """{(source, doc_id): [transaction row dicts by row_number]} for the given filing keys.

        Dates are `date`s; a filing with no stored rows is left out.
        """
        keys = set(keys)
        if not keys or not self.path.exists():
            return {}
        result = {}
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute("SELECT * FROM transactions ORDER BY source, doc_id, row_number"):
                key = (row["source"], row["doc_id"])
                if key in keys:
                    row = dict(row)
                    for name in ("transaction_date", "notification_date"):
                        row[name] = date.fromisoformat(row[name])
                    result.setdefault(key, []).append(row)
        return result

    def _connect(self):
        conn = sqlite3.connect(self.path)
        try:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if names - set(TABLES):
                raise CongressDataError(f"{self.path} holds other tables: not a congress store")
            for statement in SCHEMA:
                conn.execute(statement)
        except BaseException:
            conn.close()
            raise
        return conn
