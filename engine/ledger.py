"""The contest ledger: the only code that changes cash or positions.

Money is stored as integer cents. Quantities and prices are exact Decimal
strings. Times are UTC ISO 8601 strings. Every fill, rejection, settlement and
split runs in one BEGIN IMMEDIATE transaction, so two processes sharing a
database serialise. Short options (the wheel's) are rows of asset class
`option` with negative quantity and cost basis; see docs/OPTIONS.md.
"""
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import UTC, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from pathlib import Path

from engine.options import (
    MULTIPLIER,
    collateral_cents,
    contract_symbol,
    parse_contract,
    usable_option_quote,
)
from marketdata.calendar import NEW_YORK

SCHEMA_VERSION = 1
ASSET_CLASSES = ("stock", "crypto", "option")
SIDES = ("buy", "sell")
CRYPTO_STEP = Decimal("0.00000001")  # 8 decimal places
BUSY_TIMEOUT_MS = 10000

SCHEMA = f"""
BEGIN;
CREATE TABLE competitors (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    market TEXT NOT NULL,
    source TEXT NOT NULL,
    starting_cash_cents INTEGER NOT NULL
);
CREATE TABLE cash (
    competitor_id TEXT PRIMARY KEY REFERENCES competitors(id),
    cash_cents INTEGER NOT NULL
);
CREATE TABLE positions (
    competitor_id TEXT NOT NULL REFERENCES competitors(id),
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    quantity TEXT NOT NULL,
    cost_basis_cents INTEGER NOT NULL,
    PRIMARY KEY (competitor_id, symbol)
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    order_key TEXT UNIQUE NOT NULL,
    competitor_id TEXT NOT NULL REFERENCES competitors(id),
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity TEXT,
    notional_cents INTEGER,
    status TEXT NOT NULL,
    reject_reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE fills (
    id INTEGER PRIMARY KEY,
    order_id INTEGER UNIQUE NOT NULL REFERENCES orders(id),
    competitor_id TEXT NOT NULL REFERENCES competitors(id),
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity TEXT NOT NULL,
    price TEXT NOT NULL,
    gross_cents INTEGER NOT NULL,
    realized_pnl_cents INTEGER,
    filled_at TEXT NOT NULL
);
CREATE TABLE cash_journal (
    id INTEGER PRIMARY KEY,
    competitor_id TEXT NOT NULL REFERENCES competitors(id),
    kind TEXT NOT NULL,
    symbol TEXT,
    fill_id INTEGER REFERENCES fills(id),
    amount_cents INTEGER NOT NULL,
    realized_pnl_cents INTEGER,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TRIGGER cash_journal_no_update BEFORE UPDATE ON cash_journal
BEGIN SELECT RAISE(ABORT, 'cash_journal is append-only'); END;
CREATE TRIGGER cash_journal_no_delete BEFORE DELETE ON cash_journal
BEGIN SELECT RAISE(ABORT, 'cash_journal is append-only'); END;
PRAGMA user_version = {SCHEMA_VERSION};
COMMIT;
"""


@dataclass(frozen=True)
class OrderRequest:
    competitor_id: str
    order_key: str
    symbol: str
    asset_class: str
    side: str
    quantity: Decimal | int | None = None
    notional: Decimal | int | None = None  # dollars


@dataclass(frozen=True)
class OrderResult:
    order_id: int
    status: str  # "filled" or "rejected"
    reject_reason: str | None = None
    quantity: Decimal | None = None
    fill_price: Decimal | None = None
    gross_cents: int | None = None
    realized_pnl_cents: int | None = None  # sells and option buys to close only


def connect(db_path):
    """Open an existing database file read-write. Never creates one."""
    uri = Path(db_path).resolve().as_uri() + "?mode=rw"
    conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def create_schema(conn):
    conn.executescript(SCHEMA)


def add_competitors(conn, competitors, starting_cash):
    cents = _to_cents(starting_cash)
    with _transaction(conn):
        for c in competitors:
            conn.execute(
                "INSERT INTO competitors (id, name, market, source, starting_cash_cents)"
                " VALUES (?, ?, ?, ?, ?)",
                (c.id, c.name, c.market, c.source, cents),
            )
            conn.execute("INSERT INTO cash (competitor_id, cash_cents) VALUES (?, ?)", (c.id, cents))


@contextmanager
def _transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _to_cents(dollars):
    cents = Decimal(dollars) * 100
    if cents != cents.to_integral_value():
        raise ValueError(f"{dollars} has fractions of a cent")
    return int(cents)


def _dollars(cents):
    return Decimal(cents).scaleb(-2)


def _utc(at):
    return at.astimezone(UTC).isoformat()


def _check_number(name, value):
    if isinstance(value, float):
        raise TypeError(f"{name} is a float; use Decimal or int")
    if not isinstance(value, (Decimal, int)):
        raise TypeError(f"{name} must be Decimal or int, not {type(value).__name__}")
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError(f"{name} must be a finite number, not {value}")


def _removed(held_cost, quantity, held_qty):
    """The cost basis taken off when `quantity` of `held_qty` (both > 0) leaves: pro rata, half up."""
    if quantity == held_qty:
        return held_cost
    return int((Decimal(held_cost) * quantity / held_qty).to_integral_value(ROUND_HALF_UP))


def _insert_journal(conn, competitor_id, kind, symbol, fill_id, amount_cents, realized_pnl_cents,
                    note, created_at):
    conn.execute(
        "INSERT INTO cash_journal (competitor_id, kind, symbol, fill_id, amount_cents,"
        " realized_pnl_cents, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (competitor_id, kind, symbol, fill_id, amount_cents, realized_pnl_cents, note, created_at),
    )


class Ledger:
    def __init__(self, db_path, season, calendar, clock):
        if not Path(db_path).is_file():
            raise FileNotFoundError(f"no season database at {db_path}")
        self.season = season
        self.calendar = calendar
        self.clock = clock
        self.conn = connect(db_path)
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            self.conn.close()
            raise RuntimeError(
                f"database schema version is {version}, this code expects {SCHEMA_VERSION}"
            )

    def close(self):
        self.conn.close()

    def _now(self):
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock returned a naive datetime")
        return now

    def _check_competitor(self, competitor_id):
        row = self.conn.execute("SELECT 1 FROM competitors WHERE id = ?", (competitor_id,)).fetchone()
        if row is None:
            raise ValueError(f"unknown competitor {competitor_id!r}")

    # ---- orders ----

    def submit(self, order: OrderRequest, quote) -> OrderResult:
        self._validate(order, quote)
        now = self._now()
        conn = self.conn
        with _transaction(conn):
            self._check_competitor(order.competitor_id)
            existing = conn.execute(
                "SELECT id FROM orders WHERE order_key = ?", (order.order_key,)
            ).fetchone()
            if existing is not None:
                return self._stored_result(existing[0])
            return self._fill_or_reject(order, quote, now)

    def _validate(self, order, quote):
        for f in fields(order):
            if isinstance(getattr(order, f.name), float):
                raise TypeError(f"order {f.name} is a float; use Decimal or int")
        if quote is not None:
            for f in fields(quote):
                if isinstance(getattr(quote, f.name), float):
                    raise TypeError(f"quote {f.name} is a float; use Decimal or int")
            _check_number("quote price", quote.price)
            if quote.timestamp.tzinfo is None or quote.timestamp.utcoffset() is None:
                raise ValueError("quote timestamp is naive")
        if order.side not in SIDES:
            raise ValueError(f"unknown side {order.side!r}")
        if order.asset_class not in ASSET_CLASSES:
            raise ValueError(f"unknown asset class {order.asset_class!r}")
        if order.asset_class == "option":
            if parse_contract(order.symbol) is None:
                raise ValueError(f"{order.symbol!r} is not an OCC option symbol")
            if order.notional is not None:
                raise ValueError("option orders give a quantity of contracts, not a notional")
        if (order.quantity is None) == (order.notional is None):
            raise ValueError("give exactly one of quantity and notional")
        if order.quantity is not None:
            _check_number("quantity", order.quantity)
        else:
            _check_number("notional", order.notional)
            _to_cents(order.notional)

    def _fill_or_reject(self, order, quote, now):
        conn = self.conn
        notional = None if order.notional is None else Decimal(order.notional)
        quantity = None if order.quantity is None else Decimal(order.quantity)
        if order.side == "buy" or order.asset_class == "option":
            held_class = conn.execute(
                "SELECT asset_class FROM positions WHERE competitor_id = ? AND symbol = ?",
                (order.competitor_id, order.symbol),
            ).fetchone()
            if held_class is not None and held_class[0] != order.asset_class:
                raise ValueError(
                    f"{order.symbol} is already held as {held_class[0]}, not {order.asset_class}"
                )
        if order.asset_class == "option":
            reason, fill = self._decide_option(order, quote, now, quantity)
        else:
            reason, fill = self._decide(order, quote, now, quantity, notional)
        order_id = conn.execute(
            "INSERT INTO orders (order_key, competitor_id, symbol, asset_class, side, quantity,"
            " notional_cents, status, reject_reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (order.order_key, order.competitor_id, order.symbol, order.asset_class, order.side,
             None if quantity is None else str(quantity),
             None if notional is None else _to_cents(notional),
             "rejected" if reason else "filled", reason, _utc(now)),
        ).lastrowid
        if reason is not None:
            return OrderResult(order_id, "rejected", reason)

        quantity, price, gross_cents, held_qty, held_cost = fill
        realized = None
        if order.asset_class == "option" and order.side == "sell":  # sell to open: a short
            new_qty = held_qty - quantity
            new_cost = held_cost - gross_cents
            cash_change = gross_cents
        elif order.asset_class == "option":  # buy to close
            removed = _removed(held_cost, quantity, -held_qty)
            realized = -removed - gross_cents
            new_qty = held_qty + quantity
            new_cost = held_cost - removed
            cash_change = -gross_cents
        elif order.side == "buy":
            new_qty = held_qty + quantity
            new_cost = held_cost + gross_cents
            cash_change = -gross_cents
        else:
            removed = _removed(held_cost, quantity, held_qty)
            realized = gross_cents - removed
            new_qty = held_qty - quantity
            new_cost = held_cost - removed
            cash_change = gross_cents

        fill_id = conn.execute(
            "INSERT INTO fills (order_id, competitor_id, symbol, asset_class, side, quantity, price,"
            " gross_cents, realized_pnl_cents, filled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (order_id, order.competitor_id, order.symbol, order.asset_class, order.side,
             str(quantity), str(price), gross_cents, realized, _utc(now)),
        ).lastrowid
        conn.execute(
            "UPDATE cash SET cash_cents = cash_cents + ? WHERE competitor_id = ?",
            (cash_change, order.competitor_id),
        )
        self._set_position(order.competitor_id, order.symbol, order.asset_class, new_qty, new_cost)
        _insert_journal(conn, order.competitor_id, order.side, order.symbol, fill_id, cash_change,
                        realized, None, _utc(now))
        return OrderResult(order_id, "filled", None, quantity, price, gross_cents, realized)

    def _decide(self, order, quote, now, quantity, notional):
        """Return (reject_reason, None) or (None, fill details)."""
        if (quantity if quantity is not None else notional) <= 0:
            return "non_positive_amount", None
        if quantity is not None:
            if order.asset_class == "stock" and quantity != quantity.to_integral_value():
                return "invalid_quantity", None
            if order.asset_class == "crypto" and quantity % CRYPTO_STEP != 0:
                return "invalid_quantity", None
        if not self.calendar.is_open(order.asset_class, now):
            return "market_closed", None
        if (quote is None or quote.symbol != order.symbol
                or quote.asset_class != order.asset_class or quote.price <= 0):
            return "missing_quote", None
        limit = timedelta(seconds=self.season.stale_quote_seconds[order.asset_class])
        if now - quote.timestamp > limit:
            return "stale_quote", None

        slip = Decimal(self.season.slippage_bps[order.asset_class]) / 10000
        if order.side == "buy":
            price = Decimal(quote.price) * (1 + slip)
        else:
            price = Decimal(quote.price) * (1 - slip)
        if quantity is None:
            if order.asset_class == "stock":
                quantity = (notional / price).to_integral_value(ROUND_FLOOR)
            else:
                quantity = (notional / price).quantize(CRYPTO_STEP, ROUND_DOWN)
            if quantity == 0:
                return "non_positive_amount", None
        rounding = ROUND_CEILING if order.side == "buy" else ROUND_FLOOR
        gross_cents = int((quantity * price * 100).to_integral_value(rounding))

        held_qty, held_cost = self._position(order.competitor_id, order.symbol, order.asset_class)
        if order.side == "buy":
            # Cash a short put reserves cannot be spent.
            if gross_cents > self._cash_cents(order.competitor_id) - self._reserved_cents(order.competitor_id):
                return "insufficient_cash", None
        elif quantity > held_qty - self._covered_shares(order.competitor_id, order.symbol, order.asset_class):
            return "insufficient_position", None
        return None, (quantity, price, gross_cents, held_qty, held_cost)

    def _decide_option(self, order, quote, now, quantity):
        """Return (reject_reason, None) or (None, fill details) for a sell to open or a buy to close."""
        competitor_id = order.competitor_id
        contract = parse_contract(order.symbol)
        if quantity <= 0:
            return "non_positive_amount", None
        if quantity != quantity.to_integral_value():
            return "invalid_quantity", None
        market = self.conn.execute(
            "SELECT market FROM competitors WHERE id = ?", (competitor_id,)
        ).fetchone()[0]
        if market != "options":
            return "options_not_allowed", None
        if not self.calendar.is_open("option", now):
            return "market_closed", None
        if contract.expiry < now.astimezone(NEW_YORK).date():
            return "expired_contract", None
        if not usable_option_quote(quote, order.symbol):
            return "missing_quote", None
        limit = timedelta(seconds=self.season.stale_quote_seconds["option"])
        if now.astimezone(UTC) - quote.timestamp.astimezone(UTC) > limit:
            return "stale_quote", None

        held_qty, held_cost = self._position(competitor_id, order.symbol, "option")
        cash = self._cash_cents(competitor_id)
        reserved = self._reserved_cents(competitor_id)
        if order.side == "sell":  # sell to open at the bid
            price = quote.bid
            gross_cents = int((quantity * price * MULTIPLIER * 100).to_integral_value(ROUND_FLOOR))
            if contract.kind == "put":
                if collateral_cents(contract, quantity) > cash - reserved:
                    return "insufficient_collateral", None
            else:
                held_shares, _cost = self._position(competitor_id, contract.underlying, "stock")
                uncovered = held_shares - self._covered_shares(competitor_id, contract.underlying, "stock")
                if quantity * MULTIPLIER > uncovered:
                    return "insufficient_shares", None
        else:  # buy to close at the ask
            price = quote.ask
            gross_cents = int((quantity * price * MULTIPLIER * 100).to_integral_value(ROUND_CEILING))
            if quantity > -held_qty:
                return "insufficient_position", None
            released = collateral_cents(contract, quantity) if contract.kind == "put" else 0
            if cash - gross_cents < reserved - released:
                return "insufficient_cash", None
        return None, (quantity, price, gross_cents, held_qty, held_cost)

    def _cash_cents(self, competitor_id):
        return self.conn.execute(
            "SELECT cash_cents FROM cash WHERE competitor_id = ?", (competitor_id,)
        ).fetchone()[0]

    def _short_options(self, competitor_id):
        """[(symbol, Contract, contracts short)] of the competitor's open options."""
        rows = self.conn.execute(
            "SELECT symbol, quantity FROM positions WHERE competitor_id = ? AND asset_class = 'option'"
            " ORDER BY symbol",
            (competitor_id,),
        ).fetchall()
        return [(symbol, parse_contract(symbol), -Decimal(quantity)) for symbol, quantity in rows]

    def _reserved_cents(self, competitor_id):
        """The collateral of the competitor's open short puts, in cents."""
        return sum(collateral_cents(c, n) for _s, c, n in self._short_options(competitor_id) if c.kind == "put")

    def _covered_shares(self, competitor_id, symbol, asset_class):
        """Shares of `symbol` that the competitor's open short calls cover (0 unless a stock)."""
        if asset_class != "stock":
            return 0
        return sum(n * MULTIPLIER for _s, c, n in self._short_options(competitor_id)
                   if c.kind == "call" and c.underlying == symbol)

    def _position(self, competitor_id, symbol, asset_class):
        """Quantity and cost basis held; a holding of the other asset class counts as none."""
        row = self.conn.execute(
            "SELECT quantity, cost_basis_cents FROM positions"
            " WHERE competitor_id = ? AND symbol = ? AND asset_class = ?",
            (competitor_id, symbol, asset_class),
        ).fetchone()
        if row is None:
            return Decimal(0), 0
        return Decimal(row[0]), row[1]

    def _set_position(self, competitor_id, symbol, asset_class, quantity, cost_basis_cents):
        if quantity == 0:
            self.conn.execute(
                "DELETE FROM positions WHERE competitor_id = ? AND symbol = ?", (competitor_id, symbol)
            )
            return
        self.conn.execute(
            "INSERT INTO positions (competitor_id, symbol, asset_class, quantity, cost_basis_cents)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT (competitor_id, symbol)"
            " DO UPDATE SET quantity = excluded.quantity, cost_basis_cents = excluded.cost_basis_cents",
            (competitor_id, symbol, asset_class, str(quantity), cost_basis_cents),
        )

    def _stored_result(self, order_id):
        status, reason, quantity, price, gross, realized = self.conn.execute(
            "SELECT o.status, o.reject_reason, f.quantity, f.price, f.gross_cents, f.realized_pnl_cents"
            " FROM orders o LEFT JOIN fills f ON f.order_id = o.id WHERE o.id = ?",
            (order_id,),
        ).fetchone()
        if status == "rejected":
            return OrderResult(order_id, status, reason)
        return OrderResult(order_id, status, None, Decimal(quantity), Decimal(price), gross, realized)

    # ---- splits ----

    def apply_split(self, symbol, numerator, denominator, quote=None):
        for name, value in (("numerator", numerator), ("denominator", denominator)):
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive int")
        if quote is not None:
            if isinstance(quote.price, bool):
                raise TypeError("quote price is a bool; use Decimal or int")
            _check_number("quote price", quote.price)
            if quote.symbol != symbol or quote.asset_class != "stock" or quote.price <= 0:
                raise ValueError(f"split of {symbol} needs a stock quote of {symbol} with a positive price")
        now = _utc(self._now())
        conn = self.conn
        with _transaction(conn):
            self._split_options(symbol, numerator, denominator, now)
            rows = conn.execute(
                "SELECT competitor_id, quantity, cost_basis_cents FROM positions"
                " WHERE symbol = ? AND asset_class = 'stock' ORDER BY competitor_id",
                (symbol,),
            ).fetchall()
            for competitor_id, quantity, cost in rows:
                held = int(Decimal(quantity))
                whole, remainder = divmod(held * numerator, denominator)
                cash_in_lieu = 0
                removed = 0
                if remainder:
                    if (quote is None or quote.symbol != symbol or quote.asset_class != "stock"
                            or quote.price <= 0):
                        raise ValueError(f"split of {symbol} leaves a fraction and needs a quote with a positive price")
                    cash_in_lieu = int(
                        (Decimal(remainder) * quote.price * 100 / denominator).to_integral_value(ROUND_FLOOR)
                    )
                    removed = int(
                        (Decimal(cost) * remainder / (held * numerator)).to_integral_value(ROUND_HALF_UP)
                    )
                note = f"split {numerator}-for-{denominator}: {held} -> {whole}"
                if remainder:
                    note += f" (+{remainder}/{denominator} share paid as cash in lieu)"
                self._set_position(competitor_id, symbol, "stock", Decimal(whole), cost - removed)
                conn.execute(
                    "UPDATE cash SET cash_cents = cash_cents + ? WHERE competitor_id = ?",
                    (cash_in_lieu, competitor_id),
                )
                _insert_journal(conn, competitor_id, "split", symbol, None, cash_in_lieu,
                                cash_in_lieu - removed, note, now)

    def _split_options(self, symbol, numerator, denominator, now):
        """Adjust every open short option on `symbol` for a split, inside apply_split's transaction.

        A whole forward split (k = numerator / denominator) turns n contracts at strike K
        into n x k contracts at K / k, with the cost basis unchanged. Any other ratio, or
        a new strike that is not a multiple of 0.001, raises ValueError.
        """
        conn = self.conn
        rows = [(cid, s, Decimal(q), cost) for cid, s, q, cost in conn.execute(
            "SELECT competitor_id, symbol, quantity, cost_basis_cents FROM positions"
            " WHERE asset_class = 'option' ORDER BY competitor_id, symbol").fetchall()
            if parse_contract(s).underlying == symbol]
        if not rows:
            return
        ratio = f"{numerator}-for-{denominator}"
        if numerator % denominator:
            cid, s = rows[0][:2]
            raise ValueError(f"split {ratio} of {symbol} is not a whole forward split and {cid} holds"
                             f" option {s}: apply it after the option settles (docs/OPTIONS.md)")
        k = numerator // denominator
        moved = []
        for cid, s, quantity, cost in rows:
            c = parse_contract(s)
            try:
                new = contract_symbol(c.underlying, c.expiry, c.kind, c.strike / k)
            except ValueError:
                raise ValueError(f"split {ratio} of {symbol}: {cid}'s option {s} would get strike"
                                 f" {c.strike / k}, not a multiple of 0.001") from None
            conn.execute("DELETE FROM positions WHERE competitor_id = ? AND symbol = ?", (cid, s))
            moved.append((cid, s, quantity, cost, new))
        for cid, s, quantity, cost, new in moved:
            self._set_position(cid, new, "option", quantity * k, cost)
            note = f"split {ratio}: {s} x{-quantity} -> {new} x{-quantity * k}"
            _insert_journal(conn, cid, "split", new, None, 0, None, note, now)

    # ---- settlement ----

    def settle_option(self, competitor_id, symbol, close):
        """Settle an expired short option from its underlying's raw close on the expiry day.

        Put, close < strike: assigned (shares bought at the strike). Call, close > strike:
        called away (shares sold at the strike). Otherwise it expires worthless. Returns
        `assigned`, `called_away` or `expired`, or None when no such short is held.
        """
        if isinstance(close, bool):
            raise TypeError("close is a bool; use Decimal or int")
        _check_number("close", close)
        if close <= 0:
            raise ValueError(f"close must be > 0, not {close}")
        contract = parse_contract(symbol)
        if contract is None:
            raise ValueError(f"{symbol!r} is not an OCC option symbol")
        session = self.calendar.session(contract.expiry)
        if session is None:
            raise ValueError(f"{symbol} expires {contract.expiry}, not a trading day")
        now = self._now()
        if now.astimezone(UTC) < session[1].astimezone(UTC):
            raise ValueError(f"{symbol} cannot settle before the {contract.expiry} close")
        conn = self.conn
        with _transaction(conn):
            self._check_competitor(competitor_id)
            row = conn.execute(
                "SELECT quantity, cost_basis_cents FROM positions"
                " WHERE competitor_id = ? AND symbol = ? AND asset_class = 'option'",
                (competitor_id, symbol),
            ).fetchone()
            if row is None:
                return None
            contracts, cost = -Decimal(row[0]), row[1]
            strike = contract.strike
            shares = contracts * MULTIPLIER
            if contract.kind == "put" and close < strike:
                outcome, kind, side, word = "assigned", "assign", "buy", "assigned"
            elif contract.kind == "call" and close > strike:
                outcome, kind, side, word = "called_away", "call_away", "sell", "called away"
            else:
                outcome, kind, side, word = "expired", None, None, "expired"
            note = (f"{word}: {contract.underlying} {contract.kind} {format(strike.normalize(), 'f')}"
                    f" expired {contract.expiry.isoformat()}, close {close}")
            at = _utc(now)
            key = f"settle:{competitor_id}:{symbol}"
            # Option leg: the short leaves at 0; the premium in its cost basis is realized.
            fill_id = self._settlement_fill(f"{key}:option", competitor_id, symbol, "option", "buy",
                                            contracts, Decimal(0), 0, -cost, at)
            self._set_position(competitor_id, symbol, "option", Decimal(0), 0)
            _insert_journal(conn, competitor_id, "expire", symbol, fill_id, 0, -cost, note, at)
            if side is None:
                return outcome
            # Stock leg at exactly the strike, no slippage.
            gross = int(strike * shares * 100)
            held_qty, held_cost = self._position(competitor_id, contract.underlying, "stock")
            if side == "buy":
                realized = None
                new_qty, new_cost, cash_change = held_qty + shares, held_cost + gross, -gross
            else:
                removed = _removed(held_cost, shares, held_qty)
                realized = gross - removed
                new_qty, new_cost, cash_change = held_qty - shares, held_cost - removed, gross
            fill_id = self._settlement_fill(f"{key}:stock", competitor_id, contract.underlying, "stock", side,
                                            shares, strike, gross, realized, at)
            conn.execute(
                "UPDATE cash SET cash_cents = cash_cents + ? WHERE competitor_id = ?",
                (cash_change, competitor_id),
            )
            self._set_position(competitor_id, contract.underlying, "stock", new_qty, new_cost)
            _insert_journal(conn, competitor_id, kind, contract.underlying, fill_id, cash_change, realized,
                            note, at)
            return outcome

    def _settlement_fill(self, order_key, competitor_id, symbol, asset_class, side, quantity, price,
                         gross_cents, realized, at):
        """Insert a filled settlement order and its fill; returns the fill id."""
        order_id = self.conn.execute(
            "INSERT INTO orders (order_key, competitor_id, symbol, asset_class, side, quantity,"
            " notional_cents, status, reject_reason, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, NULL, 'filled', NULL, ?)",
            (order_key, competitor_id, symbol, asset_class, side, str(quantity), at),
        ).lastrowid
        return self.conn.execute(
            "INSERT INTO fills (order_id, competitor_id, symbol, asset_class, side, quantity, price,"
            " gross_cents, realized_pnl_cents, filled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (order_id, competitor_id, symbol, asset_class, side, str(quantity), str(price), gross_cents,
             realized, at),
        ).lastrowid

    # ---- reads ----

    def starting_cash(self, competitor_id):
        row = self.conn.execute(
            "SELECT starting_cash_cents FROM competitors WHERE id = ?", (competitor_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown competitor {competitor_id!r}")
        return _dollars(row[0])

    def cash(self, competitor_id):
        row = self.conn.execute(
            "SELECT cash_cents FROM cash WHERE competitor_id = ?", (competitor_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown competitor {competitor_id!r}")
        return _dollars(row[0])

    def reserved_cash(self, competitor_id):
        """Cash held as collateral by the competitor's open short puts, in dollars."""
        self._check_competitor(competitor_id)
        return _dollars(self._reserved_cents(competitor_id))

    def positions(self, competitor_id):
        rows = self.conn.execute(
            "SELECT symbol, asset_class, quantity, cost_basis_cents FROM positions"
            " WHERE competitor_id = ? ORDER BY symbol",
            (competitor_id,),
        ).fetchall()
        result = []
        for symbol, asset_class, quantity, cost in rows:
            quantity = Decimal(quantity)
            result.append({
                "symbol": symbol,
                "asset_class": asset_class,
                "quantity": quantity,
                "cost_basis": _dollars(cost),
                "average_cost": Decimal(cost) / 100 / quantity,
            })
        return result

    def orders(self, competitor_id):
        return self._dicts(
            "SELECT id, order_key, symbol, asset_class, side, quantity, notional_cents, status,"
            " reject_reason, created_at FROM orders WHERE competitor_id = ? ORDER BY id",
            competitor_id,
        )

    def fills(self, competitor_id):
        return self._dicts(
            "SELECT id, order_id, symbol, asset_class, side, quantity, price, gross_cents,"
            " realized_pnl_cents, filled_at FROM fills WHERE competitor_id = ? ORDER BY id",
            competitor_id,
        )

    def journal(self, competitor_id):
        return self._dicts(
            "SELECT id, kind, symbol, fill_id, amount_cents, realized_pnl_cents, note, created_at"
            " FROM cash_journal WHERE competitor_id = ? ORDER BY id",
            competitor_id,
        )

    def _dicts(self, sql, competitor_id):
        cursor = self.conn.execute(sql, (competitor_id,))
        names = [d[0] for d in cursor.description]
        result = []
        for row in cursor.fetchall():
            item = dict(zip(names, row))
            for key in ("quantity", "price"):
                if item.get(key) is not None:
                    item[key] = Decimal(item[key])
            result.append(item)
        return result
