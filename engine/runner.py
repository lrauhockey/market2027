"""Runs strategies and records every run, its orders, its report and its error.

Tables `runs`, `run_orders`, `run_rejections`, `run_reports` and `strategy_state`
sit in the season database, created with CREATE TABLE IF NOT EXISTS; the
ledger's user_version is left alone. No connection is shared between threads: each call opens its own, and
each executed run opens its own Ledger. A strategy never runs twice at once:
the runner holds an exclusive flock on `<db_path>.locks/<competitor_id>.lock`
for the whole run.
"""
import fcntl
import json
import logging
import os
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from engine import ledger, options
from engine.ledger import Ledger, OrderRequest, connect
from engine.schedule import slots
from engine.strategy import (
    STATE_SCHEMA,
    Account,
    Order,
    RunContext,
    StateStore,
    _decode,
)
from marketdata.base import MarketDataError

logger = logging.getLogger("runner")

LATE_LIMIT = timedelta(minutes=15)
ERROR_LIMIT = 500  # characters
INTERRUPTED_ERROR = "interrupted: the process running it stopped before the run ended"
# Only the slot's own unique key counts as "already recorded"; any other integrity error raises.
ON_SLOT_CONFLICT = " ON CONFLICT (competitor_id, schedule, slot_at) DO NOTHING"

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY,
        competitor_id TEXT NOT NULL REFERENCES competitors(id),
        schedule TEXT NOT NULL,
        slot_at TEXT,
        trigger TEXT NOT NULL,
        dry_run INTEGER NOT NULL,
        status TEXT NOT NULL,
        started_at TEXT,
        ended_at TEXT,
        order_count INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (competitor_id, schedule, slot_at)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_orders (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        seq INTEGER NOT NULL,
        symbol TEXT NOT NULL,
        asset_class TEXT NOT NULL,
        side TEXT NOT NULL,
        quantity TEXT,
        notional_cents INTEGER,
        status TEXT NOT NULL,
        reject_reason TEXT,
        ledger_order_id INTEGER,
        UNIQUE (run_id, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_rejections (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        seq INTEGER NOT NULL,
        item TEXT NOT NULL,
        reason TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS run_reports (
        run_id INTEGER PRIMARY KEY REFERENCES runs(id),
        report TEXT NOT NULL
    )
    """,
    STATE_SCHEMA,
)


@dataclass(frozen=True)
class RunResult:
    run_id: int | None  # None for already_done and busy
    status: str  # ok, error, missed, interrupted, already_done or busy
    orders: tuple = ()  # run_orders rows as dicts, by seq
    error: str | None = None
    rejections: tuple = ()  # run_rejections rows as dicts, by seq
    report: object = None  # the run's decoded report, or None


def error_text(exc):
    """`<ExceptionType>: <message>` on one line, at most ERROR_LIMIT characters."""
    try:
        message = str(exc)
    except Exception:  # noqa: BLE001 - a broken __str__ must not hide the error
        message = "(message could not be shown)"
    text = f"{type(exc).__name__}: {message}"
    # Lone surrogates (e.g. from a parsed model reply) cannot be stored or printed: escape them.
    text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    return " ".join(text.split())[:ERROR_LIMIT]


def _utc(at):
    return at.astimezone(UTC).isoformat()


def _check_amount(name, value):
    if isinstance(value, bool):
        raise TypeError(f"{name} is a bool; use Decimal or int")
    ledger._check_number(name, value)
    if value <= 0:
        raise ValueError(f"{name} must be > 0, not {value}")


def validate_orders(result):
    """Check a strategy's result; returns a tuple of Orders or raises."""
    if not isinstance(result, (list, tuple)):
        raise TypeError(f"run must return a list or tuple of Order, not {type(result).__name__}")
    for seq, order in enumerate(result):
        where = f"order {seq}"
        if not isinstance(order, Order):
            raise TypeError(f"{where} is a {type(order).__name__}, not an Order")
        if not isinstance(order.symbol, str) or not order.symbol:
            raise ValueError(f"{where} symbol must be a non-empty str")
        if not isinstance(order.asset_class, str) or order.asset_class not in ledger.ASSET_CLASSES:
            raise ValueError(f"{where} has unknown asset class {order.asset_class!r}")
        if not isinstance(order.side, str) or order.side not in ledger.SIDES:
            raise ValueError(f"{where} has unknown side {order.side!r}")
        if (order.quantity is None) == (order.notional is None):
            raise ValueError(f"{where} must give exactly one of quantity and notional")
        if order.notional is not None:
            if order.asset_class == "option":
                raise ValueError(f"{where} option orders give a quantity of contracts, not a notional")
            _check_amount(f"{where} notional", order.notional)
            ledger._to_cents(order.notional)
            continue
        quantity = order.quantity
        _check_amount(f"{where} quantity", quantity)
        quantity = Decimal(quantity)
        if order.asset_class in ("stock", "option") and quantity != quantity.to_integral_value():
            raise ValueError(f"{where} {order.asset_class} quantity {quantity} is not whole")
        if order.asset_class == "option" and options.parse_contract(order.symbol) is None:
            raise ValueError(f"{where} symbol {order.symbol!r} is not an OCC option symbol")
        if order.asset_class == "crypto" and quantity % ledger.CRYPTO_STEP != 0:
            raise ValueError(f"{where} crypto quantity {quantity} is not a multiple of {ledger.CRYPTO_STEP}")
    return tuple(result)


class Runner:
    def __init__(self, db_path, season, registry, market_data, clock, llm=None):
        """`llm`: None, or a zero-argument callable returning an object with complete_json(...).

        It is called once per executed run, in the thread doing the run; the object's
        close(), when it has one, is called when the run ends.
        """
        if not Path(db_path).is_file():
            raise FileNotFoundError(f"no season database at {db_path}")
        self.db_path = db_path
        self.season = season
        self.registry = registry
        self.market_data = market_data
        self.clock = clock
        self.llm = llm
        self.lock_dir = Path(f"{db_path}.locks")
        with closing(connect(db_path)) as conn:
            known = {row[0] for row in conn.execute("SELECT id FROM competitors")}
            for competitor_id in registry.implemented():
                if competitor_id not in known:
                    raise ValueError(
                        f"database {db_path} has no competitor {competitor_id!r}; check --db and --season"
                    )
            for sql in SCHEMA:
                conn.execute(sql)

    def _now(self):
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock returned a naive datetime")
        return now

    def _schedule(self, strategy, schedule_name):
        for schedule in strategy.schedules:
            if schedule.name == schedule_name:
                return schedule
        raise ValueError(f"strategy {strategy.id!r} has no schedule named {schedule_name!r}")

    # ---- entry points ----

    def run_slot(self, competitor_id, schedule_name, slot_at) -> RunResult:
        """Run one scheduled slot at most once; record it missed when 15 minutes late or more."""
        strategy = self.registry.strategy(competitor_id)
        schedule = self._schedule(strategy, schedule_name)
        if not isinstance(slot_at, datetime):
            raise TypeError(f"slot_at must be a datetime, not {type(slot_at).__name__}")
        if slot_at.tzinfo is None or slot_at.utcoffset() is None:
            raise ValueError("slot_at must be a timezone-aware datetime")
        # Compare in UTC: same-zone New York datetimes compare by wall time around the fall back.
        slot_at = slot_at.astimezone(UTC)
        if slot_at not in slots(schedule, self.market_data.calendar, slot_at,
                                slot_at + timedelta(microseconds=1)):
            raise ValueError(f"{slot_at.isoformat()} is not a slot of schedule {schedule_name!r}")
        now = self._now().astimezone(UTC)
        if slot_at > now:
            raise ValueError(f"slot {slot_at.isoformat()} is in the future")
        key = _utc(slot_at)

        with closing(connect(self.db_path)) as conn:
            row = conn.execute(
                "SELECT id FROM runs WHERE competitor_id = ? AND schedule = ? AND slot_at = ?",
                (competitor_id, schedule_name, key),
            ).fetchone()
            if row is not None:
                return RunResult(None, "already_done")
            if now - slot_at >= LATE_LIMIT:
                cursor = conn.execute(
                    "INSERT INTO runs (competitor_id, schedule, slot_at, trigger, dry_run, status,"
                    " created_at) VALUES (?, ?, ?, 'schedule', 0, 'missed', ?)" + ON_SLOT_CONFLICT,
                    (competitor_id, schedule_name, key, _utc(now)),
                )
                if cursor.rowcount == 0:
                    return RunResult(None, "already_done")
                return RunResult(cursor.lastrowid, "missed")

        lock = self._lock(competitor_id)
        if lock is None:
            return RunResult(None, "busy")
        try:
            run_id = self._start(competitor_id, schedule_name, key, "schedule", False)
        except BaseException:
            os.close(lock)
            raise
        if run_id is None:  # a racing process recorded this slot first
            os.close(lock)
            return RunResult(None, "already_done")
        return self._execute(strategy, schedule_name, slot_at, False, run_id, lock)

    def run_now(self, competitor_id, schedule_name=None) -> RunResult:
        """Dry-run a strategy once, outside its schedule. Never fills a scheduled slot.

        Always a dry run: no manual run places an order or changes cash, positions or state.
        """
        strategy = self.registry.strategy(competitor_id)
        if schedule_name is None:
            schedule_name = strategy.schedules[0].name
        self._schedule(strategy, schedule_name)
        self._now()
        lock = self._lock(competitor_id)
        if lock is None:
            return RunResult(None, "busy")
        try:
            run_id = self._start(competitor_id, schedule_name, None, "manual", True)
        except BaseException:
            os.close(lock)
            raise
        return self._execute(strategy, schedule_name, None, True, run_id, lock)

    # ---- locking and run rows ----

    def _lock(self, competitor_id):
        """An open fd holding the strategy's exclusive lock, or None when another run has it."""
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_dir / f"{competitor_id}.lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _start(self, competitor_id, schedule_name, slot_key, trigger, dry_run):
        """With the lock held: mark rows left running as interrupted, then insert ours.

        Returns the new run id, or None when the slot is already recorded.
        """
        now = _utc(self._now())
        with closing(connect(self.db_path)) as conn, ledger._transaction(conn):
            conn.execute(
                "UPDATE runs SET status = 'interrupted', ended_at = ?, error = ?"
                " WHERE competitor_id = ? AND status = 'running'",
                (now, INTERRUPTED_ERROR, competitor_id),
            )
            cursor = conn.execute(
                "INSERT INTO runs (competitor_id, schedule, slot_at, trigger, dry_run, status,"
                " started_at, created_at) VALUES (?, ?, ?, ?, ?, 'running', ?, ?)" + ON_SLOT_CONFLICT,
                (competitor_id, schedule_name, slot_key, trigger, int(dry_run), now, now),
            )
            return cursor.lastrowid if cursor.rowcount else None

    def _execute(self, strategy, schedule_name, slot_at, dry_run, run_id, lock):
        status, error = "interrupted", INTERRUPTED_ERROR
        try:
            status, error = self._run_strategy(strategy, schedule_name, slot_at, dry_run, run_id)
        except Exception as exc:
            logger.exception("run %s of %s failed outside the strategy", run_id, strategy.id)
            status, error = "error", error_text(exc)
        finally:
            try:
                with closing(connect(self.db_path)) as conn:
                    conn.execute(
                        "UPDATE runs SET status = ?, ended_at = ?, error = ?, order_count ="
                        " (SELECT COUNT(*) FROM run_orders WHERE run_id = runs.id) WHERE id = ?",
                        (status, _utc(self._now()), error, run_id),
                    )
            finally:
                os.close(lock)
        return RunResult(run_id, status, tuple(self.run_orders(run_id)), error,
                         tuple(self.run_rejections(run_id)), self.run_report(run_id))

    def _run_strategy(self, strategy, schedule_name, slot_at, dry_run, run_id):
        """Returns (status, error)."""
        competitor_id = strategy.id
        led = Ledger(self.db_path, self.season, self.market_data.calendar, self.clock)
        client = None
        try:
            client = None if self.llm is None else self.llm()
            if not dry_run:  # expired short options settle before the strategy sees the ledger
                options.settle_due(led, self.market_data, competitor_id, self._now())
            with closing(connect(self.db_path)) as conn:
                state = StateStore(conn, competitor_id, self.clock)
                context = RunContext(
                    competitor_id=competitor_id, run_id=run_id, schedule=schedule_name,
                    slot_at=slot_at, dry_run=dry_run, clock=self.clock,
                    market_data=self.market_data, account=Account(led, competitor_id), state=state,
                    llm=client,
                )
                try:
                    orders = validate_orders(strategy.run(context))
                except Exception as exc:
                    logger.exception("run %s of %s: strategy error", run_id, competitor_id)
                    return "error", error_text(exc)
                with ledger._transaction(conn):
                    if not dry_run:
                        state.write()
                    self._record_orders(conn, run_id, orders, "dry_run" if dry_run else "not_submitted")
                    self._record_rejections(conn, run_id, context.rejections)
                    for text in context.reports:
                        conn.execute("INSERT INTO run_reports (run_id, report) VALUES (?, ?)", (run_id, text))
                if dry_run:
                    return "ok", None
                return self._submit(conn, led, competitor_id, run_id, orders)
        finally:
            try:
                close = getattr(client, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:
                        logger.exception("run %s of %s: closing the LLM client failed", run_id, competitor_id)
            finally:
                led.close()

    def _record_orders(self, conn, run_id, orders, status):
        for seq, order in enumerate(orders):
            conn.execute(
                "INSERT INTO run_orders (run_id, seq, symbol, asset_class, side, quantity,"
                " notional_cents, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, seq, order.symbol, order.asset_class, order.side,
                 None if order.quantity is None else str(Decimal(order.quantity)),
                 None if order.notional is None else ledger._to_cents(order.notional), status),
            )

    def _record_rejections(self, conn, run_id, rejections):
        for seq, item, reason in rejections:
            conn.execute(
                "INSERT INTO run_rejections (run_id, seq, item, reason) VALUES (?, ?, ?, ?)",
                (run_id, seq, item, reason),
            )

    def _submit(self, conn, led, competitor_id, run_id, orders):
        for seq, order in enumerate(orders):
            try:
                try:
                    quote = self.market_data.latest_quotes([order.symbol], order.asset_class).get(order.symbol)
                except MarketDataError:
                    quote = None
                result = led.submit(OrderRequest(
                    competitor_id=competitor_id, order_key=f"{competitor_id}:{run_id}:{seq}",
                    symbol=order.symbol, asset_class=order.asset_class, side=order.side,
                    quantity=order.quantity, notional=order.notional,
                ), quote)
            except Exception as exc:
                logger.exception("run %s of %s: order %s failed", run_id, competitor_id, seq)
                conn.execute("UPDATE run_orders SET status = 'error' WHERE run_id = ? AND seq = ?",
                             (run_id, seq))
                return "error", error_text(exc)
            conn.execute(
                "UPDATE run_orders SET status = ?, reject_reason = ?, ledger_order_id = ?"
                " WHERE run_id = ? AND seq = ?",
                (result.status, result.reject_reason, result.order_id, run_id, seq),
            )
        return "ok", None

    # ---- reads ----

    def runs(self, competitor_id=None, limit=None):
        """Run rows as dicts, newest first."""
        sql = "SELECT * FROM runs"
        params = []
        if competitor_id is not None:
            sql += " WHERE competitor_id = ?"
            params.append(competitor_id)
        sql += " ORDER BY id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return self._dicts(sql, params)

    def run_orders(self, run_id):
        """A run's order rows as dicts, by seq."""
        rows = self._dicts("SELECT * FROM run_orders WHERE run_id = ? ORDER BY seq", [run_id])
        for row in rows:
            if row["quantity"] is not None:
                row["quantity"] = Decimal(row["quantity"])
        return rows

    def run_rejections(self, run_id):
        """A run's refused decision items as dicts, by seq. `item` is the JSON text."""
        return self._dicts("SELECT * FROM run_rejections WHERE run_id = ? ORDER BY seq, id", [run_id])

    def run_report(self, run_id):
        """A run's decoded report, or None when it has none."""
        rows = self._dicts("SELECT report FROM run_reports WHERE run_id = ?", [run_id])
        return _decode(json.loads(rows[0]["report"])) if rows else None

    def latest_report(self, competitor_id, schedule_name):
        """(run row as a dict, decoded report) of the newest real run with a report, or None.

        Dry runs are left out, so the result is always a run that could trade.
        """
        rows = self._dicts(
            "SELECT runs.*, run_reports.report AS report_text FROM runs"
            " JOIN run_reports ON run_reports.run_id = runs.id"
            " WHERE runs.competitor_id = ? AND runs.schedule = ? AND runs.dry_run = 0"
            " ORDER BY runs.id DESC LIMIT 1",
            [competitor_id, schedule_name],
        )
        if not rows:
            return None
        row = rows[0]
        return row, _decode(json.loads(row.pop("report_text")))

    def last_slot_at(self, competitor_id, schedule_name):
        """The latest slot recorded for a competitor and schedule (any status), or None."""
        with closing(connect(self.db_path)) as conn:
            row = conn.execute(
                "SELECT MAX(slot_at) FROM runs WHERE competitor_id = ? AND schedule = ?",
                (competitor_id, schedule_name),
            ).fetchone()
        return None if row[0] is None else datetime.fromisoformat(row[0])

    def _dicts(self, sql, params):
        with closing(connect(self.db_path)) as conn:
            cursor = conn.execute(sql, params)
            names = [d[0] for d in cursor.description]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
