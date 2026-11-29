import sqlite3
import subprocess
import sys
import threading
from dataclasses import fields
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

import pytest

from engine.ledger import Ledger
from engine.registry import build_registry
from engine.runner import Runner, RunResult, error_text
from engine.schedule import every_day, market_days
from engine.strategy import Account, Order, RunContext
from llm.errors import ProviderError
from marketdata.base import MarketDataError
from marketdata.calendar import NEW_YORK, MarketCalendar
from tests.runner_fakes import (
    DEV_SEASON,
    SEASON,
    A,
    B,
    FakeClock,
    FakeStrategy,
    FreshQuotes,
    dump,
    make_db,
    make_runner,
)

SLOT = datetime(2027, 1, 4, 9, 45, tzinfo=NEW_YORK)
EARLIER = SLOT - timedelta(minutes=10)
TWO_SLOTS = (market_days("d", time(9, 35), time(9, 45)),)
BUY = Order("XYZ", "stock", "buy", quantity=10)


@pytest.fixture
def db(tmp_path):
    return make_db(tmp_path)


@pytest.fixture
def clock():
    return FakeClock(SLOT + timedelta(minutes=1))


def cash(db, competitor):
    led = Ledger(db, SEASON, MarketCalendar(), lambda: SLOT)
    try:
        return led.cash(competitor)
    finally:
        led.close()


def rows(db, sql, *params):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# ---- recording ----

def test_ok_run_records_row_orders_and_fill(db, clock):
    s = FakeStrategy(A, orders=[BUY])
    runner = make_runner(db, [s], clock)
    result = runner.run_slot(A, "d", SLOT)
    assert result.status == "ok"
    assert result.error is None
    [order] = result.orders
    assert order["status"] == "filled" and order["seq"] == 0 and order["quantity"] == 10
    [run] = runner.runs(A)
    assert run["status"] == "ok"
    assert run["slot_at"] == "2027-01-04T14:45:00+00:00"
    assert run["trigger"] == "schedule" and run["dry_run"] == 0
    assert run["started_at"] == run["ended_at"] == "2027-01-04T14:46:00+00:00"
    assert run["order_count"] == 1
    assert cash(db, A) < SEASON.starting_cash
    assert runner.run_orders(result.run_id) == list(result.orders)


def test_context_fields(db, clock):
    s = FakeStrategy(A)
    runner = make_runner(db, [s], clock)
    result = runner.run_slot(A, "d", SLOT)
    [ctx] = s.calls
    assert {f.name for f in fields(RunContext)} == {
        "competitor_id", "run_id", "schedule", "slot_at", "dry_run", "clock", "market_data",
        "account", "state", "llm", "rejections", "reports"}
    assert ctx.llm is None and ctx.rejections == [] and result.rejections == ()
    assert ctx.competitor_id == A and ctx.run_id == result.run_id and ctx.schedule == "d"
    assert ctx.slot_at == SLOT and ctx.dry_run is False
    assert ctx.clock() == clock.now
    assert ctx.market_data is runner.market_data
    assert isinstance(ctx.account, Account)


def test_account_is_read_only_and_own_only():
    public = {n for n in dir(Account) if not n.startswith("_")}
    assert public == {"cash", "starting_cash", "positions", "orders", "fills", "slippage_bps",
                      "stale_quote_seconds", "reserved_cash"}


def test_account_reads_own_competitor(db, clock):
    seen = {}

    def look(ctx):
        seen["cash"] = ctx.account.cash()
        seen["positions"] = ctx.account.positions()
        seen["fills"] = ctx.account.fills()
        seen["orders"] = ctx.account.orders()
        seen["start"] = ctx.account.starting_cash()
        return []

    b = FakeStrategy(B, orders=[BUY])
    a = FakeStrategy(A, action=look)
    runner = make_runner(db, [a, b], clock)
    runner.run_slot(B, "d", SLOT)
    runner.run_slot(A, "d", SLOT)
    assert seen == {"cash": SEASON.starting_cash, "positions": [], "fills": [], "orders": [],
                    "start": SEASON.starting_cash}


def test_order_has_no_competitor_key_or_price():
    assert [f.name for f in fields(Order)] == ["symbol", "asset_class", "side", "quantity", "notional"]


def test_order_keys_and_competitor(db, clock):
    s = FakeStrategy(A, orders=[BUY, Order("XYZ", "stock", "sell", quantity=4)])
    runner = make_runner(db, [s], clock)
    result = runner.run_slot(A, "d", SLOT)
    led = Ledger(db, SEASON, MarketCalendar(), clock)
    keys = [o["order_key"] for o in led.orders(A)]
    led.close()
    assert keys == [f"{A}:{result.run_id}:0", f"{A}:{result.run_id}:1"]
    assert rows(db, "SELECT DISTINCT competitor_id FROM orders") == [(A,)]
    assert [o["ledger_order_id"] for o in result.orders] == [1, 2]


def test_missing_quote_is_rejected_and_run_ok(db, clock):
    s = FakeStrategy(A, orders=[Order("NOPE", "stock", "buy", quantity=1)])
    result = make_runner(db, [s], clock).run_slot(A, "d", SLOT)
    assert result.status == "ok"
    assert result.orders[0]["status"] == "rejected"
    assert result.orders[0]["reject_reason"] == "missing_quote"


def test_market_data_error_gives_missing_quote(db, clock):
    class Failing(FreshQuotes):
        def latest_quotes(self, symbols, asset_class):
            raise MarketDataError("down")

    s = FakeStrategy(A, orders=[BUY])
    result = make_runner(db, [s], clock, Failing(clock)).run_slot(A, "d", SLOT)
    assert result.status == "ok"
    assert result.orders[0]["reject_reason"] == "missing_quote"


def test_submit_raising_marks_row_and_run_error(db, clock):
    # A stock buy of a symbol held as crypto makes the ledger raise ValueError.
    seed = FakeStrategy(A, schedules=(every_day("c", 30),),
                        orders=[Order("XYZ", "crypto", "buy", quantity=1)])
    clock.now = datetime(2027, 1, 4, 9, 31, tzinfo=NEW_YORK)
    make_runner(db, [seed], clock).run_slot(A, "c", datetime(2027, 1, 4, 9, 30, tzinfo=NEW_YORK))
    s = FakeStrategy(A, orders=[Order("XYZ", "stock", "buy", quantity=1), BUY])
    clock.now = SLOT + timedelta(minutes=1)
    result = make_runner(db, [s], clock).run_slot(A, "d", SLOT)
    assert result.status == "error"
    assert result.error.startswith("ValueError: XYZ is already held as crypto")
    assert [o["status"] for o in result.orders] == ["error", "not_submitted"]
    assert result.orders[0]["ledger_order_id"] is None
    assert make_runner(db, [s], clock).runs(A)[0]["order_count"] == 2


def test_rejection_does_not_make_run_error(db, clock):
    s = FakeStrategy(A, orders=[Order("XYZ", "stock", "sell", quantity=1)])
    result = make_runner(db, [s], clock).run_slot(A, "d", SLOT)
    assert result.status == "ok"
    assert result.orders[0]["reject_reason"] == "insufficient_position"


# ---- errors ----

def test_strategy_error_text_is_one_line(db, clock):
    s = FakeStrategy(A, action=lambda ctx: (_ for _ in ()).throw(RuntimeError("boom\nline two")))
    result = make_runner(db, [s], clock).run_slot(A, "d", SLOT)
    assert result.status == "error"
    assert result.error == "RuntimeError: boom line two"
    [run] = make_runner(db, [s], clock).runs(A)
    assert run["error"] == "RuntimeError: boom line two"
    assert run["ended_at"] is not None


def test_llm_error_is_a_run_error(db, clock):
    def fail(ctx):
        raise ProviderError("model\tdown\r\n", retryable=False)

    result = make_runner(db, [FakeStrategy(A, action=fail)], clock).run_slot(A, "d", SLOT)
    assert result.status == "error"
    assert result.error == "ProviderError: model down"


def test_error_text_truncated_and_survives_bad_str():
    assert len(error_text(ValueError("x" * 2000))) == 500

    class Odd(Exception):
        def __str__(self):
            raise RuntimeError("no")

    assert error_text(Odd()) == "Odd: (message could not be shown)"


def test_traceback_goes_to_runner_logger(db, clock, caplog):
    def fail(ctx):
        raise RuntimeError("boom")

    make_runner(db, [FakeStrategy(A, action=fail)], clock).run_slot(A, "d", SLOT)
    [record] = [r for r in caplog.records if r.name == "runner"]
    assert record.exc_info is not None


def test_keyboard_interrupt_finishes_row_and_releases_lock(db, clock):
    def stop(ctx):
        raise KeyboardInterrupt

    s = FakeStrategy(A, action=stop)
    runner = make_runner(db, [s], clock)
    with pytest.raises(KeyboardInterrupt):
        runner.run_now(A)
    [run] = runner.runs(A)
    assert run["status"] == "interrupted" and run["ended_at"] is not None
    s.action = None
    assert runner.run_now(A).status == "ok"


# ---- validation ----

BAD_RESULTS = [
    [Order("XYZ", "stock", "buy", quantity=1.0)],
    [Order("XYZ", "stock", "buy", quantity=True)],
    [Order("XYZ", "stock", "buy", notional=True)],
    [Order("XYZ", "stock", "buy", quantity=Decimal("NaN"))],
    [Order("XYZ", "stock", "buy", quantity=Decimal("Infinity"))],
    [Order("XYZ", "stock", "buy", quantity=0)],
    [Order("XYZ", "stock", "buy", notional=Decimal(-5))],
    [Order("XYZ", "stock", "buy", quantity=Decimal("1.5"))],
    [Order("XYZ", "stock", "buy", notional=Decimal("10.001"))],
    [Order("BTC/USD", "crypto", "buy", quantity=Decimal("0.000000001"))],
    [Order("XYZ", "stock", "hold", quantity=1)],
    [Order("XYZ", "bond", "buy", quantity=1)],
    [Order("", "stock", "buy", quantity=1)],
    [Order(None, "stock", "buy", quantity=1)],
    [Order("XYZ", "stock", "buy", quantity=1, notional=10)],
    [Order("XYZ", "stock", "buy")],
    [Order("XYZ", "stock", "buy", quantity="1")],
    [Order("XYZ", "stock", "buy", notional=Decimal("1E+999999"))],
    [Order("BTC/USD", "crypto", "buy", quantity=Decimal("1E+999999"))],
    [BUY, {"symbol": "XYZ"}],
    [BUY, None],
    BUY,
    None,
    "orders",
]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("bad", BAD_RESULTS)
def test_invalid_orders_are_run_errors(db, clock, bad, dry_run):
    # A scheduled run is real; a manual run is always a dry run.
    def act(ctx):
        ctx.state.set("seen", 1)
        return bad

    runner = make_runner(db, [FakeStrategy(A, action=act)], clock)
    before = dump(db)
    result = runner.run_now(A) if dry_run else runner.run_slot(A, "d", SLOT)
    assert result.status == "error"
    assert result.orders == ()
    assert dump(db) == before
    assert rows(db, "SELECT * FROM strategy_state") == []
    assert rows(db, "SELECT * FROM run_orders") == []


def test_valid_amounts_accepted(db, clock):
    orders = [
        Order("XYZ", "stock", "buy", quantity=Decimal("2.000")),
        Order("XYZ", "stock", "buy", notional=Decimal("100.10")),
        Order("BTC/USD", "crypto", "buy", quantity=Decimal("0.00000001")),
    ]
    result = make_runner(db, [FakeStrategy(A, orders=orders)], clock).run_now(A)
    assert result.status == "ok"
    assert [o["status"] for o in result.orders] == ["dry_run"] * 3
    assert result.orders[1]["notional_cents"] == 10010
    assert result.orders[2]["quantity"] == Decimal("0.00000001")


# ---- slots and duplicates ----

def test_same_slot_runs_once(db, clock):
    s = FakeStrategy(A)
    runner = make_runner(db, [s], clock)
    assert runner.run_slot(A, "d", SLOT).status == "ok"
    again = runner.run_slot(A, "d", SLOT.astimezone(UTC))
    assert again == RunResult(None, "already_done")
    assert len(s.calls) == 1
    assert len(runner.runs()) == 1


def test_missed_slot_is_recorded_not_run(db, clock):
    s = FakeStrategy(A)
    runner = make_runner(db, [s], clock)
    clock.now = SLOT + timedelta(minutes=15)
    result = runner.run_slot(A, "d", SLOT)
    assert result.status == "missed"
    assert s.calls == []
    [run] = runner.runs(A)
    assert run["status"] == "missed" and run["started_at"] is None and run["ended_at"] is None
    assert run["order_count"] == 0
    assert runner.run_slot(A, "d", SLOT).status == "already_done"


def test_just_under_fifteen_minutes_runs(db, clock):
    s = FakeStrategy(A)
    clock.now = SLOT + timedelta(minutes=14, seconds=59, microseconds=999999)
    assert make_runner(db, [s], clock).run_slot(A, "d", SLOT).status == "ok"


@pytest.mark.parametrize("competitor, schedule, slot", [
    (A, "d", datetime(2027, 1, 4, 9, 45)),
    (A, "d", SLOT + timedelta(minutes=1)),
    (A, "d", SLOT + timedelta(days=5)),  # Saturday
    (A, "d", SLOT + timedelta(days=1)),  # future
    (A, "nope", SLOT),
    ("nobody", "d", SLOT),
    (B, "d", SLOT),
])
def test_run_slot_rejects_bad_requests(db, clock, competitor, schedule, slot):
    runner = make_runner(db, [FakeStrategy(A)], clock)
    with pytest.raises(ValueError):
        runner.run_slot(competitor, schedule, slot)
    assert runner.runs() == []


def test_run_slot_needs_aware_clock(db):
    runner = make_runner(db, [FakeStrategy(A)], FakeClock(datetime(2027, 1, 4, 15, 0)))
    with pytest.raises(ValueError, match="naive"):
        runner.run_slot(A, "d", SLOT)
    assert runner.runs() == []


@pytest.mark.parametrize("competitor, schedule", [(A, "nope"), ("nobody", None), (B, None)])
def test_run_now_rejects_bad_requests(db, clock, competitor, schedule):
    runner = make_runner(db, [FakeStrategy(A)], clock)
    with pytest.raises(ValueError):
        runner.run_now(competitor, schedule)
    assert runner.runs() == []


def test_unknown_and_not_implemented_have_distinct_messages(db, clock):
    runner = make_runner(db, [FakeStrategy(A)], clock)
    with pytest.raises(ValueError, match="unknown competitor"):
        runner.run_now("nobody")
    with pytest.raises(ValueError, match="not implemented"):
        runner.run_now(B)


def test_manual_run_does_not_fill_slot(db, clock):
    s = FakeStrategy(A, schedules=(market_days("d", time(9, 45)), market_days("e", time(9, 30))))
    runner = make_runner(db, [s], clock)
    manual = runner.run_now(A)
    assert manual.status == "ok"
    [run] = runner.runs(A)
    assert run["trigger"] == "manual" and run["slot_at"] is None and run["schedule"] == "d"
    assert runner.run_slot(A, "d", SLOT).status == "ok"
    assert runner.run_now(A, "e").status == "ok"
    assert [r["schedule"] for r in runner.runs(A)] == ["e", "d", "d"]
    assert len(runner.runs(A, limit=2)) == 2


# ---- the lock ----

def _blocking(competitor):
    entered, release = threading.Event(), threading.Event()

    def act(ctx):
        entered.set()
        release.wait(10)
        return []

    return FakeStrategy(competitor, action=act), entered, release


def test_busy_while_running_and_other_strategy_runs(db, clock):
    a, entered, release = _blocking(A)
    a.schedules = (market_days("d", time(9, 45)), market_days("e", time(9, 40)))
    b = FakeStrategy(B, orders=[BUY])
    runner = make_runner(db, [a, b], clock)
    other = make_runner(db, [a, b], clock)
    results = {}
    t = threading.Thread(target=lambda: results.setdefault("a", runner.run_slot(A, "d", SLOT)))
    t.start()
    try:
        assert entered.wait(10)
        side = {}

        def from_thread():
            side["now"] = runner.run_now(A)
            side["other_now"] = other.run_now(A)
            side["other_slot"] = other.run_slot(A, "e", SLOT - timedelta(minutes=5))
            side["b"] = other.run_slot(B, "d", SLOT)

        t2 = threading.Thread(target=from_thread)
        t2.start()
        t2.join(10)
        assert side["now"] == RunResult(None, "busy")
        assert side["other_now"] == RunResult(None, "busy")
        assert side["other_slot"] == RunResult(None, "busy")
        assert side["b"].status == "ok"
        assert side["b"].orders[0]["status"] == "filled"
        # A's own slot is already recorded (running), so asking again is a duplicate.
        assert other.run_slot(A, "d", SLOT) == RunResult(None, "already_done")
        assert [(r["competitor_id"], r["status"]) for r in runner.runs()] == [(B, "ok"), (A, "running")]
    finally:
        release.set()
        t.join(10)
    assert results["a"].status == "ok"
    assert [r["competitor_id"] for r in runner.runs()] == [B, A]


def test_run_slot_busy_records_nothing(db, clock):
    a, entered, release = _blocking(A)
    runner = make_runner(db, [a], clock)
    t = threading.Thread(target=runner.run_now, args=(A,))
    t.start()
    try:
        assert entered.wait(10)
        assert runner.run_slot(A, "d", SLOT) == RunResult(None, "busy")
        assert len(runner.runs()) == 1
    finally:
        release.set()
        t.join(10)


def test_lock_held_by_another_process_is_busy(db, clock):
    runner = make_runner(db, [FakeStrategy(A)], clock)
    runner.lock_dir.mkdir()
    lock = runner.lock_dir / f"{A}.lock"
    code = (
        "import fcntl, sys\n"
        f"f = open({str(lock)!r}, 'w')\n"
        "fcntl.flock(f, fcntl.LOCK_EX)\n"
        "print('locked', flush=True)\n"
        "sys.stdin.read()\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "locked"
        assert runner.run_slot(A, "d", SLOT) == RunResult(None, "busy")
        assert runner.runs() == []
    finally:
        proc.stdin.close()
        proc.wait(10)
    assert runner.run_slot(A, "d", SLOT).status == "ok"


def test_lock_file_location(db, clock):
    runner = make_runner(db, [FakeStrategy(A)], clock)
    runner.run_now(A)
    assert (db.parent / f"{db.name}.locks" / f"{A}.lock").is_file()


def test_left_running_row_becomes_interrupted(db, clock):
    runner = make_runner(db, [FakeStrategy(A), FakeStrategy(B)], clock)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO runs (competitor_id, schedule, slot_at, trigger, dry_run, status, started_at,"
        " created_at) VALUES (?, 'd', NULL, 'manual', 0, 'running', 'x', 'x')", (A,))
    conn.commit()
    conn.close()
    runner.run_now(B)
    assert runner.runs(A)[0]["status"] == "running"
    runner.run_slot(A, "d", SLOT)
    stale = runner.runs(A)[-1]
    assert stale["status"] == "interrupted"
    assert stale["ended_at"] == "2027-01-04T14:46:00+00:00"
    assert stale["error"]


# ---- dry runs ----

def test_example_dry_run_changes_nothing_then_scheduled_run_fills(tmp_path):
    db = make_db(tmp_path, DEV_SEASON)
    clock = FakeClock(datetime(2026, 11, 30, 9, 40, tzinfo=NEW_YORK))
    runner = Runner(db, DEV_SEASON, build_registry(DEV_SEASON), FreshQuotes(clock), clock)
    before = dump(db)
    result = runner.run_now("example-spy")
    assert result.status == "ok"
    [order] = result.orders
    assert order["status"] == "dry_run" and order["symbol"] == "SPY"
    assert order["notional_cents"] == 9800000
    assert dump(db) == before
    assert runner.runs()[0]["dry_run"] == 1

    live = runner.run_slot("example-spy", "open", datetime(2026, 11, 30, 9, 35, tzinfo=NEW_YORK))
    assert live.status == "ok"
    assert live.orders[0]["status"] == "filled"
    led = Ledger(db, DEV_SEASON, MarketCalendar(), clock)
    assert led.cash("example-spy") < DEV_SEASON.starting_cash
    assert led.positions("example-spy")[0]["symbol"] == "SPY"
    led.close()
    assert runner.run_now("example-spy").orders == ()


def test_dry_run_state_is_discarded(db, clock):
    def act(ctx):
        ctx.state.set("k", "v")
        assert ctx.state.get("k") == "v"
        return []

    runner = make_runner(db, [FakeStrategy(A, action=act)], clock)
    assert runner.run_now(A).status == "ok"
    assert rows(db, "SELECT * FROM strategy_state") == []
    assert runner.run_slot(A, "d", SLOT).status == "ok"
    assert rows(db, "SELECT key, value FROM strategy_state") == [("k", '"v"')]


def test_manual_run_is_always_a_dry_run(db, clock):
    def act(ctx):
        ctx.state.set("k", 1)
        return [BUY]

    s = FakeStrategy(A, action=act)
    runner = make_runner(db, [s], clock)
    before = dump(db)
    result = runner.run_now(A)
    assert result.status == "ok"
    assert [o["status"] for o in result.orders] == ["dry_run"]
    assert s.calls[0].dry_run is True
    [run] = runner.runs(A)
    assert run["trigger"] == "manual" and run["dry_run"] == 1
    assert dump(db) == before
    assert rows(db, "SELECT * FROM strategy_state") == []
    with pytest.raises(TypeError):
        runner.run_now(A, dry_run=False)
    assert len(runner.runs()) == 1


# ---- state store ----

def test_state_round_trips_across_runs(db, clock):
    value = {"price": Decimal("1.10"), "list": [1, "a", None, True, Decimal("-0.5"), {"x": []}],
             "nested": {"deep": {"decimal": "not a tag"}}}
    seen = []

    def act(ctx):
        seen.append(ctx.state.get("v", "missing"))
        ctx.state.set("v", value)
        ctx.state.set("d", Decimal("1.10"))
        return []

    runner = make_runner(db, [FakeStrategy(A, schedules=TWO_SLOTS, action=act)], clock)
    runner.run_slot(A, "d", EARLIER)
    runner.run_slot(A, "d", SLOT)
    assert seen[0] == "missing"
    assert seen[1] == value
    assert isinstance(seen[1]["price"], Decimal) and str(seen[1]["price"]) == "1.10"


@pytest.mark.parametrize("bad", [1.5, [1, 2.5], {"a": {"b": [0.1]}}, (1, 2), {1: "x"}, object(),
                                 {"a": {1, 2}}])
def test_state_rejects_other_types(db, clock, bad):
    errors = []

    def act(ctx):
        try:
            ctx.state.set("k", bad)
        except TypeError as exc:
            errors.append(exc)
        return []

    make_runner(db, [FakeStrategy(A, action=act)], clock).run_slot(A, "d", SLOT)
    assert len(errors) == 1
    assert rows(db, "SELECT * FROM strategy_state") == []


@pytest.mark.parametrize("key, error", [("", ValueError), (None, TypeError), (1, TypeError)])
def test_state_key_must_be_non_empty_str(db, clock, key, error):
    errors = []

    def act(ctx):
        for call in (lambda: ctx.state.get(key), lambda: ctx.state.set(key, 1),
                     lambda: ctx.state.delete(key)):
            try:
                call()
            except error:
                errors.append(1)
        return []

    make_runner(db, [FakeStrategy(A, action=act)], clock).run_now(A)
    assert len(errors) == 3


def test_state_is_per_competitor(db, clock):
    seen = {}

    def write(ctx):
        ctx.state.set("k", "a")
        return []

    def read(ctx):
        seen["k"] = ctx.state.get("k")
        ctx.state.delete("k")
        return []

    runner = make_runner(db, [FakeStrategy(A, action=write), FakeStrategy(B, action=read)], clock)
    runner.run_slot(A, "d", SLOT)
    runner.run_slot(B, "d", SLOT)
    assert seen == {"k": None}
    assert rows(db, "SELECT competitor_id, key FROM strategy_state") == [(A, "k")]


def test_state_delete_and_buffered_reads(db, clock):
    seen = []

    def act(ctx):
        seen.append(ctx.state.get("k"))
        if ctx.state.get("k") is None:
            ctx.state.set("k", 1)
        else:
            ctx.state.delete("k")
            seen.append(ctx.state.get("k", "gone"))
        return []

    runner = make_runner(db, [FakeStrategy(A, schedules=TWO_SLOTS, action=act)], clock)
    runner.run_slot(A, "d", EARLIER)
    runner.run_slot(A, "d", SLOT)
    assert seen == [None, 1, "gone"]
    assert rows(db, "SELECT * FROM strategy_state") == []


def test_state_from_failed_run_is_not_saved(db, clock):
    def act(ctx):
        ctx.state.set("k", 1)
        raise RuntimeError("fail")

    make_runner(db, [FakeStrategy(A, action=act)], clock).run_slot(A, "d", SLOT)
    assert rows(db, "SELECT * FROM strategy_state") == []


def test_state_get_returns_a_copy(db, clock):
    def act(ctx):
        ctx.state.set("k", [1])
        ctx.state.get("k").append(2)
        assert ctx.state.get("k") == [1]
        return []

    assert make_runner(db, [FakeStrategy(A, action=act)], clock).run_now(A).status == "ok"


# ---- construction ----

def test_runner_never_creates_database(tmp_path, clock):
    path = tmp_path / "none.db"
    with pytest.raises(FileNotFoundError):
        make_runner(path, [], clock)
    assert not path.exists()


def test_runner_tables_keep_user_version(db, clock):
    make_runner(db, [], clock)
    make_runner(db, [], clock)
    assert rows(db, "PRAGMA user_version") == [(1,)]
    names = {r[0] for r in rows(db, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"runs", "run_orders", "strategy_state"} <= names


# ---- round 1 review fixes ----

def test_runner_rejects_database_without_the_competitor(tmp_path, clock):
    db = make_db(tmp_path)  # made from season.toml: no example-spy
    with pytest.raises(ValueError, match="has no competitor 'example-spy'; check --db and --season"):
        Runner(db, DEV_SEASON, build_registry(DEV_SEASON), FreshQuotes(clock), clock)
    names = {r[0] for r in rows(db, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "runs" not in names


@pytest.mark.parametrize("late", [timedelta(minutes=1), timedelta(minutes=20)])
def test_integrity_error_other_than_the_slot_key_raises(tmp_path, late):
    db = make_db(tmp_path)
    slot = datetime(2027, 1, 4, 9, 35, tzinfo=NEW_YORK)
    clock = FakeClock(slot + late)
    runner = make_runner(db, [], clock)
    runner.registry = build_registry(DEV_SEASON)  # competitor not in the database
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        runner.run_slot("example-spy", "open", slot)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        runner.run_now("example-spy")
    assert runner.runs() == []


def test_lone_surrogate_in_error_is_stored_escaped(db, clock):
    def fail(ctx):
        raise RuntimeError("bad reply \ud800 end")

    runner = make_runner(db, [FakeStrategy(A, action=fail)], clock)
    result = runner.run_slot(A, "d", SLOT)
    assert result.status == "error"
    assert result.error == "RuntimeError: bad reply \\ud800 end"
    [run] = runner.runs(A)
    assert run["status"] == "error" and run["ended_at"] is not None
    assert run["error"] == result.error
    assert error_text(ValueError("\udfff" * 600)).encode("utf-8")


FALL_BACK_FIRST = datetime(2027, 11, 7, 1, 30, tzinfo=NEW_YORK)  # 05:30Z, first 01:30


def test_repeated_hour_new_york_slot_is_the_utc_slot(db):
    s = FakeStrategy(A, schedules=(every_day("c", 30),))
    clock = FakeClock(datetime(2027, 11, 7, 5, 35, tzinfo=UTC))
    runner = make_runner(db, [s], clock)
    assert runner.run_slot(A, "c", FALL_BACK_FIRST).status == "ok"
    assert runner.runs(A)[0]["slot_at"] == "2027-11-07T05:30:00+00:00"
    assert runner.run_slot(A, "c", datetime(2027, 11, 7, 5, 30, tzinfo=UTC)).status == "already_done"
    with pytest.raises(ValueError, match="not a slot"):
        runner.run_slot(A, "c", FALL_BACK_FIRST.replace(fold=1))  # 06:30Z: second 01:30


def test_lateness_is_measured_in_real_time_across_fall_back(db):
    s = FakeStrategy(A, schedules=(every_day("c", 30),))
    # Wall clock 01:35 (second occurrence) is 65 minutes after the first 01:30.
    clock = FakeClock(datetime(2027, 11, 7, 1, 35, fold=1, tzinfo=NEW_YORK))
    result = make_runner(db, [s], clock).run_slot(A, "c", FALL_BACK_FIRST)
    assert result.status == "missed"
    assert s.calls == []


def test_past_slot_with_new_york_clock_is_not_future(db):
    s = FakeStrategy(A, schedules=(every_day("c", 30),))
    # 01:10 second occurrence (06:10Z) is after 01:30 first occurrence (05:30Z).
    clock = FakeClock(datetime(2027, 11, 7, 1, 10, fold=1, tzinfo=NEW_YORK))
    assert make_runner(db, [s], clock).run_slot(A, "c", FALL_BACK_FIRST).status == "missed"


# ---- LLM client and rejections ----

class FakeClient:
    def __init__(self, fail_close=False):
        self.thread = threading.get_ident()
        self.closed = 0
        self.fail_close = fail_close

    def complete_json(self, *args, **kwargs):
        raise AssertionError("not called here")

    def close(self):
        self.closed += 1
        if self.fail_close:
            raise OSError("close failed")


def client_factory(made, **kwargs):
    def factory():
        made.append(FakeClient(**kwargs))
        return made[-1]
    return factory


def test_llm_factory_called_once_per_executed_run_and_closed(db, clock):
    made = []
    seen = []
    s = FakeStrategy(A, schedules=TWO_SLOTS, action=lambda ctx: seen.append(ctx.llm) or [])
    runner = make_runner(db, [s], clock, llm=client_factory(made))
    clock.now = SLOT + timedelta(minutes=1)
    assert runner.run_slot(A, "d", SLOT - timedelta(minutes=10)).status == "ok"
    assert runner.run_slot(A, "d", SLOT).status == "ok"
    assert runner.run_slot(A, "d", SLOT).status == "already_done"
    assert runner.run_now(A).status == "ok"
    assert len(made) == 3 and seen == made
    assert [c.closed for c in made] == [1, 1, 1]


def test_missed_slot_builds_no_client(db):
    made = []
    clock = FakeClock(SLOT + timedelta(minutes=15))
    runner = make_runner(db, [FakeStrategy(A)], clock, llm=client_factory(made))
    assert runner.run_slot(A, "d", SLOT).status == "missed"
    assert made == []


def test_client_is_closed_when_the_run_fails(db, clock):
    made = []

    def fail(ctx):
        raise ProviderError("down", True)

    runner = make_runner(db, [FakeStrategy(A, action=fail)], clock, llm=client_factory(made))
    assert runner.run_slot(A, "d", SLOT).status == "error"
    assert made[0].closed == 1


def test_client_close_failure_keeps_the_run_status(db, clock, caplog):
    made = []
    runner = make_runner(db, [FakeStrategy(A, orders=[BUY])], clock, llm=client_factory(made, fail_close=True))
    result = runner.run_slot(A, "d", SLOT)
    assert result.status == "ok" and result.orders[0]["status"] == "filled"
    assert any("closing the LLM client failed" in r.getMessage() for r in caplog.records)


def test_client_is_built_in_the_run_thread(db, clock):
    made = []
    runner = make_runner(db, [FakeStrategy(A)], clock, llm=client_factory(made))
    thread = threading.Thread(target=runner.run_slot, args=(A, "d", SLOT))
    thread.start()
    thread.join()
    assert made[0].thread == thread.ident


def test_factory_failure_is_an_error_run(db, clock):
    def factory():
        raise sqlite3.OperationalError("unable to open database")

    s = FakeStrategy(A)
    runner = make_runner(db, [s], clock, llm=factory)
    result = runner.run_slot(A, "d", SLOT)
    assert result.status == "error" and result.error == "OperationalError: unable to open database"
    assert s.calls == []


def reject_and(orders, *rejected):
    def action(ctx):
        for seq, item, reason in rejected:
            ctx.reject(seq, item, reason)
        return orders
    return action


def test_rejections_are_recorded_with_the_orders(db, clock):
    item = {"symbol": "XYZ", "usd": Decimal("1.50"), "n": [1, None, True]}
    s = FakeStrategy(A, action=reject_and([BUY], (3, item, "position_limit"), (1, "junk", "invalid_item")))
    runner = make_runner(db, [s], clock)
    result = runner.run_slot(A, "d", SLOT)
    assert result.status == "ok"
    expected = [(1, '"junk"', "invalid_item"),
                (3, '{"symbol":"XYZ","usd":"1.50","n":[1,null,true]}', "position_limit")]
    assert [(r["seq"], r["item"], r["reason"]) for r in runner.run_rejections(result.run_id)] == expected
    assert [(r["seq"], r["item"], r["reason"]) for r in result.rejections] == expected
    assert result.rejections[0]["run_id"] == result.run_id


def test_dry_run_records_rejections(db, clock):
    s = FakeStrategy(A, action=reject_and([BUY], (0, {"a": 1}, "unknown_symbol")))
    runner = make_runner(db, [s], clock)
    before = dump(db)
    result = runner.run_now(A)
    assert [r["reason"] for r in result.rejections] == ["unknown_symbol"]
    assert dump(db) == before


@pytest.mark.parametrize("result", [None, [object()]])
def test_no_rejections_when_the_run_is_an_error(db, clock, result):
    def action(ctx):
        ctx.reject(0, "x", "invalid_item")
        if result is None:
            raise RuntimeError("boom")
        return result

    runner = make_runner(db, [FakeStrategy(A, action=action)], clock)
    run = runner.run_slot(A, "d", SLOT)
    assert run.status == "error" and run.rejections == ()
    assert rows(db, "SELECT COUNT(*) FROM run_rejections") == [(0,)]


@pytest.mark.parametrize(("args", "error"), [
    ((True, "x", "r"), TypeError),
    (("0", "x", "r"), TypeError),
    ((-1, "x", "r"), ValueError),
    ((0, "x", ""), ValueError),
    ((0, "x", None), TypeError),
    ((0, object(), "r"), TypeError),
    ((0, 1.5j, "r"), TypeError),
])
def test_reject_checks_its_arguments(db, clock, args, error):
    caught = []

    def action(ctx):
        with pytest.raises(error):
            ctx.reject(*args)
        caught.append(True)
        return []

    runner = make_runner(db, [FakeStrategy(A, action=action)], clock)
    assert runner.run_slot(A, "d", SLOT).status == "ok"
    assert caught == [True]


def test_rejections_table_keeps_user_version(db, clock):
    make_runner(db, [FakeStrategy(A)], clock)
    names = {r[0] for r in rows(db, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "run_rejections" in names
    assert rows(db, "PRAGMA user_version") == [(1,)]


# ---- run reports ----

TABLES_AND_STATE = ("cash", "positions", "orders", "fills", "cash_journal", "strategy_state")
REPORT = {"kind": "scan", "cash": Decimal("100000.00"), "rows": [{"r": Decimal("-80.0001"), "ok": True}, None]}


def report_and(value, orders=(), then=None):
    def action(ctx):
        ctx.report({"replaced": 1})
        ctx.report(value)
        if then is not None:
            raise then
        return list(orders)
    return action


def test_report_is_stored_with_the_run_and_read_back_exactly(db, clock):
    runner = make_runner(db, [FakeStrategy(A, action=report_and(REPORT, [BUY]))], clock)
    result = runner.run_slot(A, "d", SLOT)
    assert result.status == "ok" and result.orders[0]["status"] == "filled"
    assert result.report == REPORT == runner.run_report(result.run_id)
    assert result.report["rows"][0]["r"].as_tuple() == Decimal("-80.0001").as_tuple()
    assert rows(db, "SELECT COUNT(*) FROM run_reports") == [(1,)]


def test_run_without_a_report_has_none(db, clock):
    runner = make_runner(db, [FakeStrategy(A)], clock)
    result = runner.run_slot(A, "d", SLOT)
    assert result.report is None and runner.run_report(result.run_id) is None
    assert runner.latest_report(A, "d") is None


def test_latest_report_is_the_newest_real_run_and_ignores_dry_runs(db, clock):
    reports = iter([{"n": 1}, {"n": 2}, {"n": 3}])
    runner = make_runner(db, [FakeStrategy(A, schedules=TWO_SLOTS, action=lambda ctx: ctx.report(next(reports)) or [])],
                         clock)
    first = runner.run_slot(A, "d", EARLIER)
    second = runner.run_slot(A, "d", SLOT)
    dry = runner.run_now(A, "d")
    assert dry.status == "ok" and dry.report == {"n": 3} and runner.run_report(dry.run_id) == {"n": 3}
    run, report = runner.latest_report(A, "d")
    assert report == {"n": 2} and run["id"] == second.run_id > first.run_id and run["dry_run"] == 0
    assert run == runner.runs(A)[1]
    assert runner.latest_report(A, "other") is None and runner.latest_report(B, "d") is None


def test_dry_run_report_changes_no_ledger_or_state(db, clock):
    runner = make_runner(db, [FakeStrategy(A, action=report_and(REPORT, [BUY]))], clock)
    before = dump(db, TABLES_AND_STATE)
    result = runner.run_now(A)
    assert result.report == REPORT and result.orders[0]["status"] == "dry_run"
    assert dump(db, TABLES_AND_STATE) == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("action", [report_and(REPORT, then=RuntimeError("boom")),
                                    report_and(REPORT, orders=[object()])])
def test_no_report_when_the_run_is_an_error(db, clock, action, dry_run):
    runner = make_runner(db, [FakeStrategy(A, action=action)], clock)
    result = runner.run_now(A) if dry_run else runner.run_slot(A, "d", SLOT)
    assert result.status == "error" and result.report is None
    assert rows(db, "SELECT COUNT(*) FROM run_reports") == [(0,)]
    assert runner.latest_report(A, "d") is None


@pytest.mark.parametrize("bad", [1.5, {"x": [1.5]}, {1: "a"}, object(), (1, 2)])
def test_report_rejects_values_the_state_store_rejects(db, clock, bad):
    caught = []

    def action(ctx):
        with pytest.raises(TypeError):
            ctx.report(bad)
        caught.append(True)
        return []

    runner = make_runner(db, [FakeStrategy(A, action=action)], clock)
    result = runner.run_slot(A, "d", SLOT)
    assert result.status == "ok" and result.report is None and caught == [True]


def test_float_report_makes_the_run_an_error(db, clock):
    runner = make_runner(db, [FakeStrategy(A, action=lambda ctx: ctx.report(1.5))], clock)
    result = runner.run_slot(A, "d", SLOT)
    assert result.status == "error" and result.error.startswith("TypeError")
    assert rows(db, "SELECT COUNT(*) FROM run_reports") == [(0,)]


def test_reports_table_keeps_user_version(db, clock):
    make_runner(db, [FakeStrategy(A)], clock)
    names = {r[0] for r in rows(db, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "run_reports" in names
    assert rows(db, "PRAGMA user_version") == [(1,)]


def test_missed_already_done_and_busy_have_no_report(db, clock):
    runner = make_runner(db, [FakeStrategy(A, action=report_and(REPORT))], clock)
    assert runner.run_slot(A, "d", SLOT).report == REPORT
    assert runner.run_slot(A, "d", SLOT) == RunResult(None, "already_done")
    clock.now = SLOT + timedelta(days=1, minutes=30)
    missed = runner.run_slot(A, "d", SLOT + timedelta(days=1))
    assert missed.status == "missed" and missed.report is None
