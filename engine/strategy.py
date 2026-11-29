"""What a strategy is and what it sees when it runs.

A strategy decides orders only. It gets a read-only view of its own account,
market data, the clock and its own state store, and returns `Order`s. The
runner sets the competitor and order key; the ledger sets the price.
"""
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_state (
    competitor_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (competitor_id, key)
)
"""
_DELETED = object()


@dataclass(frozen=True)
class Order:
    symbol: str
    asset_class: str  # "stock", "crypto" or "option" (an OCC contract symbol)
    side: str  # "buy" or "sell"
    quantity: Decimal | int | None = None
    notional: Decimal | int | None = None  # dollars


class Strategy:
    """Base class for strategies.

    `id`: the competitor id from the season file.
    `schedules`: a tuple of at least one `Schedule`, names unique.
    `run(context)`: returns a list or tuple of `Order`. Raising any exception
    (including `llm.errors.LLMError`) makes the run an error; nothing is
    submitted and state writes are dropped.
    """

    id: str
    schedules: tuple

    def run(self, context):
        raise NotImplementedError


class Account:
    """Read-only view of one competitor's ledger account."""

    def __init__(self, ledger, competitor_id):
        self._ledger = ledger
        self._competitor_id = competitor_id

    def cash(self):
        return self._ledger.cash(self._competitor_id)

    def starting_cash(self):
        return self._ledger.starting_cash(self._competitor_id)

    def positions(self):
        return self._ledger.positions(self._competitor_id)

    def reserved_cash(self):
        """Cash held as collateral by this competitor's open short puts, in dollars."""
        return self._ledger.reserved_cash(self._competitor_id)

    def orders(self):
        return self._ledger.orders(self._competitor_id)

    def fills(self):
        return self._ledger.fills(self._competitor_id)

    def slippage_bps(self, asset_class):
        """The slippage the ledger fills this asset class with, in basis points."""
        return self._ledger.season.slippage_bps[asset_class]

    def stale_quote_seconds(self, asset_class):
        """How old a quote may be when the ledger fills this asset class, in seconds."""
        return self._ledger.season.stale_quote_seconds[asset_class]


def _encode(value):
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise TypeError(f"state dict keys must be str, not {type(key).__name__}")
        return {"dict": {key: _encode(item) for key, item in value.items()}}
    if isinstance(value, float):
        raise TypeError("state value is a float; use Decimal or int")
    raise TypeError(f"state value of type {type(value).__name__} is not allowed")


def _decode(value):
    if isinstance(value, list):
        return [_decode(item) for item in value]
    if isinstance(value, dict):
        if "decimal" in value:
            return Decimal(value["decimal"])
        return {key: _decode(item) for key, item in value["dict"].items()}
    return value


def _check_key(key):
    if not isinstance(key, str):
        raise TypeError(f"state key must be a str, not {type(key).__name__}")
    if not key:
        raise ValueError("state key must not be empty")


class StateStore:
    """One competitor's saved values. Writes are buffered until `write`.

    Values: None, bool, int, str, Decimal, and lists or str-keyed dicts of these.
    """

    def __init__(self, conn, competitor_id, clock):
        self._conn = conn
        self._competitor_id = competitor_id
        self._clock = clock
        self._buffer = {}  # key -> JSON text, or _DELETED

    def get(self, key, default=None):
        _check_key(key)
        if key in self._buffer:
            text = self._buffer[key]
        else:
            row = self._conn.execute(
                "SELECT value FROM strategy_state WHERE competitor_id = ? AND key = ?",
                (self._competitor_id, key),
            ).fetchone()
            text = _DELETED if row is None else row[0]
        if text is _DELETED:
            return default
        return _decode(json.loads(text))

    def set(self, key, value):
        _check_key(key)
        self._buffer[key] = json.dumps(_encode(value))

    def delete(self, key):
        _check_key(key)
        self._buffer[key] = _DELETED

    def write(self):
        """Write the buffered changes. The runner calls this inside its own transaction."""
        now = self._clock().astimezone(UTC).isoformat()
        for key, text in self._buffer.items():
            if text is _DELETED:
                self._conn.execute(
                    "DELETE FROM strategy_state WHERE competitor_id = ? AND key = ?",
                    (self._competitor_id, key),
                )
            else:
                self._conn.execute(
                    "INSERT INTO strategy_state (competitor_id, key, value, updated_at)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT (competitor_id, key)"
                    " DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (self._competitor_id, key, text, now),
                )
        self._buffer = {}


@dataclass(frozen=True)
class RunContext:
    competitor_id: str
    run_id: int
    schedule: str
    slot_at: datetime | None  # None for a manual run
    dry_run: bool
    clock: Callable[[], datetime]
    market_data: Any  # a marketdata.base.MarketDataProvider
    account: Account
    state: StateStore
    llm: Any = None  # an object with complete_json(...) (llm.client.LLMClient), or None
    rejections: list = field(default_factory=list)  # (seq, item JSON text, reason), filled by reject
    reports: list = field(default_factory=list)  # the report's JSON text, set by report (at most one)

    def report(self, value):
        """Set this run's report; a later call replaces an earlier one.

        `value` takes the state store's types (Decimal round-trips exactly); any
        other type, a float included, raises TypeError here. Saved with the run's
        orders, only when `run` succeeds.
        """
        text = json.dumps(_encode(value))
        self.reports[:] = [text]

    def reject(self, seq, item, reason):
        """Record that item `seq` of this run's decision was refused.

        `item` is what the model sent (any JSON value; Decimal is written as its
        exact string). Saved with the run's orders, only when `run` succeeds.
        """
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise TypeError(f"rejection seq must be an int, not {type(seq).__name__}")
        if seq < 0:
            raise ValueError(f"rejection seq must be >= 0, not {seq}")
        if not isinstance(reason, str):
            raise TypeError(f"rejection reason must be a str, not {type(reason).__name__}")
        if not reason:
            raise ValueError("rejection reason must not be empty")
        text = json.dumps(item, default=_json_decimal, separators=(",", ":"), allow_nan=False)
        self.rejections.append((seq, text, reason))


def _json_decimal(value):
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"rejected item holds a {type(value).__name__}, not a JSON value")
