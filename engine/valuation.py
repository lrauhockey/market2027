"""Values every competitor at 16:00 ET each day, at the season end and on demand.

Tables `valuations`, `valuation_competitors`, `valuation_prices` and `benchmark`
sit in the season database, created with CREATE TABLE IF NOT EXISTS; the
ledger's user_version is left alone. Valuing reads the ledger and never writes
to it. The rules are in docs/METRICS.md.
"""
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from engine import ledger
from engine.ledger import connect
from engine.options import MULTIPLIER, usable_option_quote
from engine.runner import LATE_LIMIT
from marketdata.base import MarketDataError
from marketdata.calendar import NEW_YORK

SNAPSHOT_TIME = time(16, 0)  # New York wall time
BENCHMARK = ("SPY", "stock")
ONE_MICROSECOND = timedelta(microseconds=1)

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS valuations (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL UNIQUE,
        trigger TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS valuation_competitors (
        valuation_id INTEGER NOT NULL REFERENCES valuations(id),
        competitor_id TEXT NOT NULL REFERENCES competitors(id),
        cash_cents INTEGER NOT NULL,
        positions_value_cents INTEGER NOT NULL,
        value_cents INTEGER NOT NULL,
        position_count INTEGER NOT NULL,
        stale INTEGER NOT NULL,
        PRIMARY KEY (valuation_id, competitor_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS valuation_prices (
        valuation_id INTEGER NOT NULL REFERENCES valuations(id),
        symbol TEXT NOT NULL,
        asset_class TEXT NOT NULL,
        price TEXT NOT NULL,
        quote_at TEXT,
        source TEXT NOT NULL,
        stale INTEGER NOT NULL,
        PRIMARY KEY (valuation_id, symbol, asset_class)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS benchmark (
        season_start TEXT NOT NULL,
        symbol TEXT NOT NULL,
        day TEXT NOT NULL,
        price TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
)


@dataclass(frozen=True)
class ValuationResult:
    valuation_id: int | None  # None for already_done
    status: str  # ok, stale, missed or already_done
    at: datetime  # UTC
    competitors: tuple = ()  # dicts by season order: competitor_id, cash_cents, value_cents, stale
    spy_price: Decimal | None = None  # the benchmark's price in this snapshot, when it has one


def _utc(at):
    return at.astimezone(UTC).isoformat()


def _check_aware(name, value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")


def good_price(value):
    """A usable price: Decimal or int (not bool, not float), finite and > 0."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        return False
    if isinstance(value, Decimal) and not value.is_finite():
        return False
    return value > 0


def _per_unit(asset_class):
    """Shares one unit of quantity stands for: an option contract is 100 shares."""
    return MULTIPLIER if asset_class == "option" else 1


def valuation_slots(season, start, end):
    """Every scheduled snapshot time s with start <= s < end, sorted, as aware UTC datetimes.

    16:00 New York on every calendar day with season.start <= t < season.end, plus season.end.
    """
    _check_aware("start", start)
    _check_aware("end", end)
    # Compare in UTC: same-zone New York datetimes compare by wall time around the fall back.
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    first, last = season.start.astimezone(UTC), season.end.astimezone(UTC)
    low, high = max(start, first), min(end, last)
    result = set()
    if low < high:
        day = low.astimezone(NEW_YORK).date()
        while day <= high.astimezone(NEW_YORK).date():
            at = datetime.combine(day, SNAPSHOT_TIME, tzinfo=NEW_YORK).astimezone(UTC)
            if low <= at < high:
                result.add(at)
            day += timedelta(days=1)
    if start <= last < end:
        result.add(last)
    return sorted(result)


def baseline_day(season, calendar):
    """The first trading day whose open is at or after season.start, or None when the season ends first."""
    start = season.start.astimezone(UTC)
    day = start.astimezone(NEW_YORK).date()
    while day <= season.end.astimezone(NEW_YORK).date():
        session = calendar.session(day)
        if session is not None and session[0].astimezone(UTC) >= start:
            return day
        day += timedelta(days=1)
    return None


class Valuer:
    def __init__(self, db_path, season, market_data, clock):
        if not Path(db_path).is_file():
            raise FileNotFoundError(f"no season database at {db_path}")
        self.db_path = db_path
        self.season = season
        self.market_data = market_data
        self.clock = clock
        self._start = season.start.astimezone(UTC)
        self._end = season.end.astimezone(UTC)
        with closing(connect(db_path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != ledger.SCHEMA_VERSION:
                raise RuntimeError(
                    f"database schema version is {version}, this code expects {ledger.SCHEMA_VERSION}"
                )
            known = {row[0] for row in conn.execute("SELECT id FROM competitors")}
            for c in season.competitors:
                if c.id not in known:
                    raise ValueError(f"database {db_path} has no competitor {c.id!r}; check --db and --season")
            for sql in SCHEMA:
                conn.execute(sql)
            row = conn.execute("SELECT season_start FROM benchmark").fetchone()
        if row is not None and row[0] != _utc(self._start):
            raise ValueError(
                f"database {db_path} holds the benchmark of a season starting {row[0]},"
                f" not {_utc(self._start)}; check --db and --season"
            )

    def _now(self):
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock returned a naive datetime")
        return now.astimezone(UTC)

    # ---- entry points ----

    def snapshot_slot(self, at) -> ValuationResult:
        """Take one scheduled snapshot at most once; record it missed when 15 minutes late or more."""
        _check_aware("at", at)
        # Compare in UTC: same-zone New York datetimes compare by wall time around the fall back.
        at = at.astimezone(UTC)
        if at not in valuation_slots(self.season, at, at + ONE_MICROSECOND):
            raise ValueError(f"{at.isoformat()} is not a scheduled snapshot time")
        now = self._now()
        if at > now:
            raise ValueError(f"snapshot {at.isoformat()} is in the future")
        with closing(connect(self.db_path)) as conn:
            if self._recorded(conn, at):
                return ValuationResult(None, "already_done", at)
            if now - at >= LATE_LIMIT:
                cursor = conn.execute(
                    "INSERT INTO valuations (at, trigger, status, created_at)"
                    " VALUES (?, 'schedule', 'missed', ?) ON CONFLICT (at) DO NOTHING",
                    (_utc(at), _utc(now)),
                )
                if cursor.rowcount == 0:
                    return ValuationResult(None, "already_done", at)
                return ValuationResult(cursor.lastrowid, "missed", at)
        return self._value(at, "schedule", now)

    def snapshot_now(self) -> ValuationResult:
        """Value everyone now (the minute). Never places an order or changes the ledger."""
        now = self._now()
        at = now.replace(second=0, microsecond=0)
        if at < self._start or at > self._end:
            raise ValueError(
                f"{at.isoformat()} is outside the season ({_utc(self._start)} to {_utc(self._end)})"
            )
        with closing(connect(self.db_path)) as conn:
            if self._recorded(conn, at):
                return ValuationResult(None, "already_done", at)
        return self._value(at, "manual", now)

    # ---- reads ----

    def recorded_times(self, start):
        """The set of times (aware UTC) at or after `start` that have a valuations row."""
        _check_aware("start", start)
        with closing(connect(self.db_path)) as conn:
            rows = conn.execute("SELECT at FROM valuations WHERE at >= ?", (_utc(start),)).fetchall()
        return {datetime.fromisoformat(row[0]) for row in rows}

    def last_scheduled_at(self):
        """The newest time recorded by a scheduled snapshot (any status), or None."""
        with closing(connect(self.db_path)) as conn:
            row = conn.execute("SELECT MAX(at) FROM valuations WHERE trigger = 'schedule'").fetchone()
        return None if row[0] is None else datetime.fromisoformat(row[0])

    def baseline(self):
        """The stored benchmark baseline price, or None."""
        with closing(connect(self.db_path)) as conn:
            row = conn.execute("SELECT price FROM benchmark").fetchone()
        return None if row is None else Decimal(row[0])

    def _recorded(self, conn, at):
        return conn.execute("SELECT 1 FROM valuations WHERE at = ?", (_utc(at),)).fetchone() is not None

    # ---- valuing ----

    def _value(self, at, trigger, now):
        holdings = self._read_ledger()
        wanted = {BENCHMARK} | {(p[0], p[1]) for _cash, positions in holdings.values() for p in positions}
        quotes = self._quotes(wanted)
        baseline = self._fetch_baseline(now)
        with closing(connect(self.db_path)) as conn, ledger._transaction(conn):
            prices = self._prices(conn, at, wanted, quotes, holdings)
            competitors = []
            for c in self.season.competitors:
                cash_cents, positions = holdings[c.id]
                positions_cents = 0
                stale = False
                for symbol, asset_class, quantity, cost in positions:
                    price, _quote_at, source = prices[(symbol, asset_class)]
                    if source == "average_cost":  # its own cost basis, exact: never another holder's cost
                        positions_cents += cost
                    else:
                        positions_cents += int((quantity * price * _per_unit(asset_class) * 100)
                                               .to_integral_value(ROUND_HALF_UP))
                    stale = stale or source != "quote"
                competitors.append({
                    "competitor_id": c.id, "cash_cents": cash_cents,
                    "positions_value_cents": positions_cents, "value_cents": cash_cents + positions_cents,
                    "position_count": len(positions), "stale": stale,
                })
            spy = prices.get(BENCHMARK)
            if spy is None or spy[2] == "average_cost":
                spy = None
            stale = spy is None or any(source != "quote" for _p, _q, source in prices.values())
            status = "stale" if stale else "ok"
            cursor = conn.execute(
                "INSERT INTO valuations (at, trigger, status, created_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (at) DO NOTHING",
                (_utc(at), trigger, status, _utc(now)),
            )
            if cursor.rowcount == 0:  # another process recorded this time first
                return ValuationResult(None, "already_done", at)
            valuation_id = cursor.lastrowid
            for row in competitors:
                conn.execute(
                    "INSERT INTO valuation_competitors (valuation_id, competitor_id, cash_cents,"
                    " positions_value_cents, value_cents, position_count, stale) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (valuation_id, row["competitor_id"], row["cash_cents"], row["positions_value_cents"],
                     row["value_cents"], row["position_count"], int(row["stale"])),
                )
            for (symbol, asset_class), (price, quote_at, source) in sorted(prices.items()):
                conn.execute(
                    "INSERT INTO valuation_prices (valuation_id, symbol, asset_class, price, quote_at,"
                    " source, stale) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (valuation_id, symbol, asset_class, str(price), quote_at, source, int(source != "quote")),
                )
            if baseline is not None:
                day, price = baseline
                conn.execute(
                    "INSERT INTO benchmark (season_start, symbol, day, price, created_at)"
                    " SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM benchmark)",
                    (_utc(self._start), BENCHMARK[0], day.isoformat(), str(price), _utc(now)),
                )
        shown = tuple({k: row[k] for k in ("competitor_id", "cash_cents", "value_cents", "stale")}
                      for row in competitors)
        return ValuationResult(valuation_id, status, at, shown, None if spy is None else spy[0])

    def _read_ledger(self):
        """{competitor id: (cash cents, [(symbol, asset class, quantity, cost cents)])} from one read."""
        ids = [c.id for c in self.season.competitors]
        with closing(connect(self.db_path)) as conn:
            conn.execute("BEGIN")
            try:
                cash = dict(conn.execute("SELECT competitor_id, cash_cents FROM cash").fetchall())
                rows = conn.execute(
                    "SELECT competitor_id, symbol, asset_class, quantity, cost_basis_cents FROM positions"
                    " ORDER BY competitor_id, symbol"
                ).fetchall()
            finally:
                conn.execute("ROLLBACK")
        holdings = {cid: (cash[cid], []) for cid in ids}
        for cid, symbol, asset_class, quantity, cost in rows:
            if cid in holdings:
                holdings[cid][1].append((symbol, asset_class, Decimal(quantity), cost))
        return holdings

    def _quotes(self, wanted):
        """{(symbol, asset class): usable Quote}; one latest_quotes call per asset class."""
        result = {}
        for asset_class in sorted({ac for _s, ac in wanted}):
            symbols = sorted(s for s, ac in wanted if ac == asset_class)
            try:
                quotes = self.market_data.latest_quotes(symbols, asset_class)
            except MarketDataError:
                continue  # every price of this asset class is missing
            for symbol in symbols:
                quote = quotes.get(symbol)
                if self._usable(quote, symbol, asset_class):
                    result[(symbol, asset_class)] = quote
        return result

    @staticmethod
    def _usable(quote, symbol, asset_class):
        if asset_class == "option":
            return usable_option_quote(quote, symbol)
        if quote is None or quote.symbol != symbol or quote.asset_class != asset_class:
            return False
        if not good_price(quote.price):
            return False
        ts = quote.timestamp
        return isinstance(ts, datetime) and ts.tzinfo is not None and ts.utcoffset() is not None

    def _prices(self, conn, at, wanted, quotes, holdings):
        """{(symbol, asset class): (price, quote_at or None, source)}; SPY is absent with no price at all."""
        prices = {}
        for key in sorted(wanted):
            quote = quotes.get(key)
            if quote is not None:
                price = (quote.bid + quote.ask) / 2 if key[1] == "option" else Decimal(quote.price)
                prices[key] = (price, _utc(quote.timestamp), "quote")
                continue
            row = conn.execute(
                "SELECT p.price FROM valuation_prices p JOIN valuations v ON v.id = p.valuation_id"
                " WHERE p.symbol = ? AND p.asset_class = ? AND p.source = 'quote' AND v.status != 'missed'"
                " AND v.at < ? ORDER BY v.at DESC LIMIT 1",
                (key[0], key[1], _utc(at)),
            ).fetchone()
            if row is not None:
                prices[key] = (Decimal(row[0]), None, "last_good")
                continue
            # Never priced: each position is valued at its own cost basis. The stored row is the
            # holders' pooled average cost (their own average cost when there is one holder), per
            # share: an option's is the premium / (contracts x 100).
            held = [(q, cost) for _cash, positions in holdings.values()
                    for s, ac, q, cost in positions if (s, ac) == key]
            if held:
                quantity = sum(q for q, _cost in held)
                cost = sum(cost for _q, cost in held)
                prices[key] = (Decimal(cost) / 100 / quantity / _per_unit(key[1]), None, "average_cost")
        return prices

    def _fetch_baseline(self, now):
        """(day, open) of the benchmark baseline when it is due and not yet stored, else None."""
        with closing(connect(self.db_path)) as conn:
            if conn.execute("SELECT 1 FROM benchmark").fetchone() is not None:
                return None
        calendar = self.market_data.calendar
        day = baseline_day(self.season, calendar)
        if day is None or now < calendar.session(day)[0].astimezone(UTC):
            return None
        try:
            bars = self.market_data.daily_bars([BENCHMARK[0]], BENCHMARK[1], day, day)
        except MarketDataError:
            return None  # retried at the next snapshot
        for bar in bars.get(BENCHMARK[0], []):
            if bar.day == day and good_price(bar.open):
                return day, Decimal(bar.open)
        return None
