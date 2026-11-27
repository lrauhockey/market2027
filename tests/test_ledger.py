import inspect
import multiprocessing
import sqlite3
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from engine import ledger as ledger_module
from engine.interfaces import Quote
from engine.ledger import Ledger, OrderRequest
from engine.season import init_season, load_season

ROOT = Path(__file__).resolve().parent.parent
SEASON = load_season(ROOT / "config" / "season.toml")
NOW = datetime(2027, 1, 4, 15, 0, tzinfo=UTC)
A = "ai-claude-stocks"
B = "oversold"
C = "ai-claude-crypto"
TABLES = ("competitors", "cash", "positions", "orders", "fills", "cash_journal")


class FakeCalendar:
    def __init__(self, open_=True):
        self.open = open_
        self.calls = []

    def is_open(self, asset_class, at):
        self.calls.append((asset_class, at))
        return self.open


def clock():
    return NOW


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "season.db"
    init_season(path, SEASON)
    return path


@pytest.fixture
def calendar():
    return FakeCalendar()


@pytest.fixture
def ledger(db, calendar):
    led = Ledger(db, SEASON, calendar, clock)
    yield led
    led.close()


_keys = iter(range(1_000_000))


def order(side, symbol="XYZ", competitor=A, asset_class="stock", key=None, **amount):
    key = key if key is not None else f"k{next(_keys)}"
    return OrderRequest(competitor, key, symbol, asset_class, side, **amount)


def quote(price, symbol="XYZ", asset_class="stock", at=NOW):
    return Quote(symbol, asset_class, Decimal(price), at)


def state(led, competitor=A):
    return (led.cash(competitor), led.positions(competitor), led.fills(competitor),
            led.journal(competitor))


def assert_invariant(led):
    for c in SEASON.competitors:
        total = sum(row["amount_cents"] for row in led.journal(c.id))
        assert led.starting_cash(c.id) + Decimal(total).scaleb(-2) == led.cash(c.id)


# ---- hand-calculated fills ----

def test_buy_partial_sell_full_sell(ledger):
    r = ledger.submit(order("buy", quantity=10), quote("100.00"))
    assert r.status == "filled"
    assert r.fill_price == Decimal("100.05")
    assert r.gross_cents == 100050
    assert r.realized_pnl_cents is None
    assert ledger.cash(A) == Decimal("98999.50")
    [pos] = ledger.positions(A)
    assert pos["cost_basis"] == Decimal("1000.50")
    assert pos["average_cost"] == Decimal("100.05")

    r = ledger.submit(order("sell", quantity=4), quote("110.00"))
    assert r.fill_price == Decimal("109.945")
    assert r.gross_cents == 43978
    assert r.realized_pnl_cents == 3958  # 439.78 - 400.20 cost removed
    assert ledger.cash(A) == Decimal("99439.28")
    [pos] = ledger.positions(A)
    assert pos["quantity"] == 6
    assert pos["cost_basis"] == Decimal("600.30")
    assert pos["average_cost"] == Decimal("100.05")

    r = ledger.submit(order("sell", quantity=6), quote("90.00"))
    assert r.fill_price == Decimal("89.955")
    assert r.gross_cents == 53973
    assert r.realized_pnl_cents == -6057
    assert ledger.cash(A) == Decimal("99979.01")
    assert ledger.positions(A) == []

    fills = ledger.fills(A)
    assert [f["realized_pnl_cents"] for f in fills] == [None, 3958, -6057]
    assert [j["amount_cents"] for j in ledger.journal(A)] == [-100050, 43978, 53973]
    assert [j["kind"] for j in ledger.journal(A)] == ["buy", "sell", "sell"]
    assert [j["fill_id"] for j in ledger.journal(A)] == [f["id"] for f in fills]
    assert ledger.orders(A)[0]["created_at"] == "2027-01-04T15:00:00+00:00"
    assert_invariant(ledger)


def test_crypto_notional_buy(ledger):
    r = ledger.submit(order("buy", "BTC", C, "crypto", notional=1000), quote("50000.00", "BTC", "crypto"))
    assert r.status == "filled"
    assert r.fill_price == Decimal(50125)
    assert r.quantity == Decimal("0.01995012")
    assert r.gross_cents == 100000
    assert ledger.cash(C) == Decimal("99000.00")
    assert ledger.positions(C)[0]["quantity"] == Decimal("0.01995012")


def test_stock_notional_buy_takes_whole_shares(ledger):
    r = ledger.submit(order("buy", notional=1000), quote("100.00"))
    assert r.quantity == 9  # 1000 / 100.05 = 9.99...
    assert r.gross_cents == 90045


def test_calendar_gets_asset_class_and_clock_time(ledger, calendar):
    ledger.submit(order("buy", "ETH", C, "crypto", quantity=1), quote("10", "ETH", "crypto"))
    assert calendar.calls == [("crypto", NOW)]


# ---- rejections ----

STALE = NOW - timedelta(seconds=301)


@pytest.mark.parametrize("req, q, reason", [
    ({"side": "buy", "quantity": 0}, quote("100"), "non_positive_amount"),
    ({"side": "buy", "quantity": -1}, quote("100"), "non_positive_amount"),
    ({"side": "buy", "notional": 0}, quote("100"), "non_positive_amount"),
    ({"side": "buy", "notional": 50}, quote("100"), "non_positive_amount"),
    ({"side": "buy", "quantity": Decimal("1.5")}, quote("100"), "invalid_quantity"),
    ({"side": "buy", "asset_class": "crypto", "symbol": "BTC", "quantity": Decimal("0.123456789")},
     quote("100", "BTC", "crypto"), "invalid_quantity"),
    ({"side": "buy", "quantity": 1}, None, "missing_quote"),
    ({"side": "buy", "quantity": 1}, quote("100", "OTHER"), "missing_quote"),
    ({"side": "buy", "quantity": 1}, quote("100", asset_class="crypto"), "missing_quote"),
    ({"side": "buy", "quantity": 1}, quote("0"), "missing_quote"),
    ({"side": "buy", "quantity": 1}, quote("100", at=STALE), "stale_quote"),
    ({"side": "buy", "quantity": 1000}, quote("100"), "insufficient_cash"),
    ({"side": "sell", "quantity": 1}, quote("100"), "insufficient_position"),
    ({"side": "sell", "symbol": "HELD", "quantity": 6}, quote("100", "HELD"), "insufficient_position"),
])
def test_rejections_store_reason_and_change_nothing(ledger, req, q, reason):
    ledger.submit(order("buy", "HELD", quantity=5), quote("100", "HELD"))
    before = state(ledger)
    r = ledger.submit(order(**req), q)
    assert r.status == "rejected"
    assert r.reject_reason == reason
    assert ledger.orders(A)[-1]["reject_reason"] == reason
    assert ledger.orders(A)[-1]["status"] == "rejected"
    assert state(ledger) == before
    assert_invariant(ledger)


def test_market_closed(db):
    led = Ledger(db, SEASON, FakeCalendar(open_=False), clock)
    before = state(led)
    r = led.submit(order("buy", quantity=1), quote("100"))
    assert r.reject_reason == "market_closed"
    assert led.orders(A)[-1]["reject_reason"] == "market_closed"
    assert state(led) == before
    led.close()


def test_rejection_order(db):
    # Closed market is reported before a missing quote; a bad amount before both.
    led = Ledger(db, SEASON, FakeCalendar(open_=False), clock)
    assert led.submit(order("buy", quantity=0), None).reject_reason == "non_positive_amount"
    assert led.submit(order("buy", quantity=1), None).reject_reason == "market_closed"
    led.close()


def test_stale_limit_is_inclusive(ledger):
    r = ledger.submit(order("buy", quantity=1), quote("100", at=NOW - timedelta(seconds=300)))
    assert r.status == "filled"


@pytest.mark.parametrize("kwargs", [
    {"competitor": "nobody", "quantity": 1},
    {"side": "short", "quantity": 1},
    {"asset_class": "option", "quantity": 1},
    {"quantity": 1, "notional": 100},
    {},
])
def test_programming_errors_raise_and_store_nothing(ledger, kwargs):
    kwargs.setdefault("side", "buy")
    with pytest.raises(ValueError):
        ledger.submit(order(**kwargs), quote("100"))
    assert ledger.orders(A) == []
    assert ledger.orders("nobody") == []


def test_naive_clock_raises(db, calendar):
    led = Ledger(db, SEASON, calendar, lambda: datetime(2027, 1, 4, 10))
    with pytest.raises(ValueError):
        led.submit(order("buy", quantity=1), quote("100"))
    assert led.orders(A) == []
    led.close()


# ---- schema ----

def test_other_schema_version_is_refused(db, calendar):
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 2")
    conn.close()
    with pytest.raises(RuntimeError, match="2.*1"):
        Ledger(db, SEASON, calendar, clock)


def test_cash_journal_is_append_only(ledger):
    ledger.submit(order("buy", quantity=1), quote("100"))
    with pytest.raises(sqlite3.DatabaseError):
        ledger.conn.execute("UPDATE cash_journal SET amount_cents = 0")
    with pytest.raises(sqlite3.DatabaseError):
        ledger.conn.execute("DELETE FROM cash_journal")
    assert len(ledger.journal(A)) == 1


def test_no_real_or_float_columns_and_types(ledger):
    for table in TABLES:
        cols = ledger.conn.execute(f"PRAGMA table_info({table})").fetchall()
        assert cols
        for _, name, decl, *_ in cols:
            assert "REAL" not in decl.upper() and "FLOAT" not in decl.upper(), (table, name)
            if name.endswith("_cents"):
                assert decl == "INTEGER", (table, name)
            if name in ("quantity", "price") or name.endswith("_at"):
                assert decl == "TEXT", (table, name)


def test_connection_uses_wal_and_busy_timeout(ledger):
    assert ledger.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert ledger.conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000


# ---- splits ----

def test_forward_split(ledger):
    ledger.submit(order("buy", quantity=10), quote("100.00"))
    cash = ledger.cash(A)
    ledger.apply_split("XYZ", 3, 2)
    [pos] = ledger.positions(A)
    assert pos["quantity"] == 15
    assert pos["cost_basis"] == Decimal("1000.50")
    assert pos["average_cost"] == Decimal("100.05") * 2 / 3
    entry = ledger.journal(A)[-1]
    assert entry["kind"] == "split"
    assert entry["symbol"] == "XYZ"
    assert entry["amount_cents"] == 0
    assert "3-for-2" in entry["note"] and "10 -> 15" in entry["note"]
    assert ledger.cash(A) == cash
    assert_invariant(ledger)


def test_reverse_split_pays_cash_in_lieu(ledger):
    ledger.submit(order("buy", quantity=10), quote("100.00"))
    cash = ledger.cash(A)
    ledger.apply_split("XYZ", 1, 3, quote("330.00"))
    [pos] = ledger.positions(A)
    assert pos["quantity"] == 3
    # 1/3 share at 330.00 = 110.00; cost removed 100050 * 1/10 = 10005 cents.
    assert pos["cost_basis"] == Decimal("900.45")
    entry = ledger.journal(A)[-1]
    assert entry["amount_cents"] == 11000
    assert entry["realized_pnl_cents"] == 995
    assert ledger.cash(A) - cash == Decimal(entry["amount_cents"]).scaleb(-2)
    assert "1-for-3" in entry["note"] and "10 -> 3" in entry["note"]
    assert_invariant(ledger)


def test_fractional_split_without_quote_changes_nothing(ledger):
    ledger.submit(order("buy", quantity=9), quote("100.00"))
    ledger.submit(order("buy", quantity=10, competitor=B), quote("100.00"))
    before = (state(ledger, A), state(ledger, B))
    # A's 9 shares split evenly and come first, B's 10 do not: nothing changes for either.
    with pytest.raises(ValueError):
        ledger.apply_split("XYZ", 1, 3)
    with pytest.raises(ValueError):
        ledger.apply_split("XYZ", 1, 3, quote("330", "OTHER"))
    for price in ("0", "-1000000"):
        with pytest.raises(ValueError):
            ledger.apply_split("XYZ", 1, 3, quote(price))
    assert (state(ledger, A), state(ledger, B)) == before


@pytest.mark.parametrize("num, den", [(0, 1), (1, 0), (-2, 1), (Decimal(2), 1), (True, 1)])
def test_split_ratio_must_be_positive_ints(ledger, num, den):
    with pytest.raises(ValueError):
        ledger.apply_split("XYZ", num, den)


def test_split_for_unheld_symbol_changes_nothing(ledger):
    ledger.submit(order("buy", quantity=10), quote("100.00"))
    before = state(ledger)
    ledger.apply_split("NONE", 1, 3)
    assert state(ledger) == before


# ---- invariant, idempotency, atomicity ----

def test_cash_invariant_over_mixed_sequence(ledger):
    ledger.submit(order("buy", quantity=10), quote("100.00"))
    ledger.submit(order("buy", quantity=7, competitor=B), quote("100.00"))
    ledger.submit(order("buy", "ABC", B, notional=Decimal("2500.55")), quote("33.33", "ABC"))
    ledger.submit(order("sell", quantity=3), quote("101.17"))
    ledger.submit(order("sell", quantity=50, competitor=B), quote("100"))  # rejected
    ledger.submit(order("buy", quantity=10**6), quote("100"))  # rejected
    ledger.submit(order("buy", "BTC", C, "crypto", notional=777), quote("43210.99", "BTC", "crypto"))
    ledger.apply_split("XYZ", 1, 4, quote("405.13"))
    ledger.submit(order("sell", competitor=B, quantity=1), quote("410.02"))
    ledger.submit(order("sell", "BTC", C, "crypto", quantity=Decimal("0.005")),
                  quote("44000", "BTC", "crypto"))
    assert any(j["kind"] == "split" and j["amount_cents"] > 0 for j in ledger.journal(A))
    assert any(j["kind"] == "split" and j["amount_cents"] > 0 for j in ledger.journal(B))
    assert_invariant(ledger)


def test_repeated_order_key_fills_once(ledger):
    first = ledger.submit(order("buy", key="same", quantity=10), quote("100.00"))
    second = ledger.submit(order("buy", key="same", quantity=99), quote("200.00"))
    assert second == first
    assert len(ledger.orders(A)) == 1
    assert len(ledger.fills(A)) == 1
    assert len(ledger.journal(A)) == 1


def test_repeated_rejected_key_returns_rejection(ledger):
    first = ledger.submit(order("sell", key="r", quantity=1), quote("100"))
    ledger.submit(order("buy", quantity=1), quote("100"))
    second = ledger.submit(order("sell", key="r", quantity=1), quote("100"))
    assert second == first
    assert second.reject_reason == "insufficient_position"


def test_failure_midway_keeps_nothing(ledger, monkeypatch):
    ledger.submit(order("buy", quantity=1), quote("100"))
    before = (state(ledger), ledger.orders(A))

    def boom(*args, **kwargs):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(ledger_module, "_insert_journal", boom)
    with pytest.raises(RuntimeError):
        ledger.submit(order("buy", quantity=2), quote("100"))
    assert (state(ledger), ledger.orders(A)) == before


def _submit_twenty(db_path):
    led = Ledger(db_path, SEASON, FakeCalendar(), clock)
    for i in range(20):
        led.submit(order("buy", key=f"shared-{i}", quantity=1), quote("100.00"))
    led.close()


def test_two_processes_fill_each_key_once(db):
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_submit_twenty, args=(db,)) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    led = Ledger(db, SEASON, FakeCalendar(), clock)
    assert len(led.orders(A)) == 20
    assert len(led.fills(A)) == 20
    assert len(led.journal(A)) == 20
    assert led.positions(A)[0]["quantity"] == 20
    assert_invariant(led)
    led.close()


# ---- no caller prices, no floats ----

def test_callers_cannot_pass_a_price():
    assert not [f.name for f in fields(OrderRequest) if "price" in f.name]
    assert not [p for p in inspect.signature(Ledger.submit).parameters if "price" in p]


@pytest.mark.parametrize("req, q", [
    ({"quantity": 1.0}, quote("100")),
    ({"notional": 100.0}, quote("100")),
    ({"quantity": 1}, Quote("XYZ", "stock", 100.0, NOW)),
])
def test_floats_raise_type_error(ledger, req, q):
    with pytest.raises(TypeError):
        ledger.submit(order("buy", **req), q)
    assert ledger.orders(A) == []


@pytest.mark.parametrize("req, q", [
    ({"quantity": Decimal("NaN")}, quote("100")),
    ({"quantity": Decimal("Infinity")}, quote("100")),
    ({"quantity": 1}, quote("NaN")),
])
def test_non_finite_numbers_raise_value_error(ledger, req, q):
    with pytest.raises(ValueError):
        ledger.submit(order("buy", **req), q)
    assert ledger.orders(A) == []


# ---- the same symbol as stock and crypto ----

def test_sell_of_other_asset_class_is_insufficient_position(ledger):
    ledger.submit(order("buy", "BTC", quantity=100), quote("40", "BTC"))
    before = state(ledger)
    r = ledger.submit(order("sell", "BTC", asset_class="crypto", quantity=100),
                      quote("900", "BTC", "crypto"))
    assert r.reject_reason == "insufficient_position"
    assert state(ledger) == before


def test_buy_of_other_asset_class_raises_and_stores_nothing(ledger):
    ledger.submit(order("buy", "ETH", quantity=1), quote("40", "ETH"))
    before = (state(ledger), ledger.orders(A))
    with pytest.raises(ValueError):
        ledger.submit(order("buy", "ETH", asset_class="crypto", quantity=Decimal("0.5")),
                      quote("3000", "ETH", "crypto"))
    assert (state(ledger), ledger.orders(A)) == before
    [pos] = ledger.positions(A)
    assert pos["asset_class"] == "stock" and pos["quantity"] == 1
