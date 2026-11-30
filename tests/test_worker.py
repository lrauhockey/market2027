import dataclasses
import logging
import signal
import sqlite3
import subprocess
import sys
import threading
import time as clock_time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta

from engine.ledger import Ledger
from engine.runner import RunResult
from engine.schedule import every_day, market_days
from engine.season import init_season
from engine.strategy import Order
from engine.valuation import Valuer
from llm.errors import LLMTimeoutError
from marketdata.calendar import NEW_YORK, MarketCalendar
from tests.runner_fakes import (
    DEV_SEASON,
    ROOT,
    SEASON,
    A,
    B,
    FakeClock,
    FakeStrategy,
    FreshQuotes,
    SyncExecutor,
    make_db,
    make_runner,
)
from worker import LockedProvider, Worker, main

BUY = Order("XYZ", "stock", "buy", quantity=10)


def ny(*args):
    return datetime(*args, tzinfo=NEW_YORK)


def setup(tmp_path, strategies, now, season=SEASON):
    db = make_db(tmp_path)
    clock = FakeClock(now)
    runner = make_runner(db, strategies, clock, season=season)
    worker = Worker(runner, runner.registry, season, clock, executor=SyncExecutor())
    return runner, worker, clock


def tick_through(worker, clock, start, end, step=timedelta(minutes=10)):
    clock.now = start
    while clock.now < end:
        worker.tick()
        clock.now += step


def statuses(runner, competitor=A):
    return [(r["slot_at"], r["status"]) for r in reversed(runner.runs(competitor))]


def test_runs_on_trading_days_across_weekend_and_holiday(tmp_path):
    season = dataclasses.replace(SEASON, start=ny(2027, 1, 8, 9, 30))
    s = FakeStrategy(A)
    runner, worker, clock = setup(tmp_path, [s], ny(2027, 1, 8, 9, 0), season)
    tick_through(worker, clock, ny(2027, 1, 8, 9, 0), ny(2027, 1, 19, 12, 0))
    expected = [ny(2027, 1, d, 9, 45).astimezone(UTC).isoformat() for d in (8, 11, 12, 13, 14, 15, 19)]
    assert statuses(runner) == [(e, "ok") for e in expected]
    assert len(s.calls) == 7


def test_runs_across_dst_change(tmp_path):
    season = dataclasses.replace(SEASON, start=ny(2027, 3, 12, 9, 30))
    runner, worker, clock = setup(tmp_path, [FakeStrategy(A)], ny(2027, 3, 12, 9, 0), season)
    tick_through(worker, clock, ny(2027, 3, 12, 9, 0), ny(2027, 3, 15, 12, 0))
    assert statuses(runner) == [("2027-03-12T14:45:00+00:00", "ok"), ("2027-03-15T13:45:00+00:00", "ok")]


def test_late_check_runs_before_an_early_close(tmp_path):
    season = dataclasses.replace(SEASON, start=ny(2027, 11, 24, 9, 30))
    s = FakeStrategy(A, schedules=(market_days("sell", time(15, 45)),))
    runner, worker, clock = setup(tmp_path, [s], ny(2027, 11, 24, 9, 0), season)
    tick_through(worker, clock, ny(2027, 11, 24, 9, 0), ny(2027, 11, 29, 17, 0))
    assert statuses(runner) == [("2027-11-24T20:45:00+00:00", "ok"), ("2027-11-26T17:45:00+00:00", "ok"),
                                ("2027-11-29T20:45:00+00:00", "ok")]


def test_tick_just_before_fifteen_minutes_runs(tmp_path):
    s = FakeStrategy(A)
    runner, worker, _clock = setup(tmp_path, [s], ny(2027, 1, 4, 9, 59, 59))
    worker.tick()
    assert statuses(runner) == [("2027-01-04T14:45:00+00:00", "ok")]
    assert len(s.calls) == 1


def test_first_tick_fifteen_minutes_late_records_missed(tmp_path):
    s = FakeStrategy(A)
    runner, worker, _clock = setup(tmp_path, [s], ny(2027, 1, 4, 10, 0, 0))
    worker.tick()
    assert statuses(runner) == [("2027-01-04T14:45:00+00:00", "missed")]
    assert s.calls == []


def test_gap_records_missed_and_runs_only_current_slot(tmp_path):
    s = FakeStrategy(A)
    runner, worker, clock = setup(tmp_path, [s], ny(2027, 1, 4, 9, 50))
    worker.tick()
    clock.now = ny(2027, 1, 8, 9, 50)
    worker.tick()
    expected = [
        ("2027-01-04T14:45:00+00:00", "ok"),
        ("2027-01-05T14:45:00+00:00", "missed"),
        ("2027-01-06T14:45:00+00:00", "missed"),
        ("2027-01-07T14:45:00+00:00", "missed"),
        ("2027-01-08T14:45:00+00:00", "ok"),
    ]
    assert statuses(runner) == expected
    assert [c.slot_at for c in s.calls] == [ny(2027, 1, 4, 9, 45), ny(2027, 1, 8, 9, 45)]
    for minutes in (5, 30, 600):
        clock.now = ny(2027, 1, 8, 9, 50) + timedelta(minutes=minutes)
        worker.tick()
    assert statuses(runner) == expected
    assert len(s.calls) == 2


def test_worker_starting_mid_season_records_earlier_slots_missed(tmp_path):
    runner, worker, _clock = setup(tmp_path, [FakeStrategy(A)], ny(2027, 1, 6, 9, 46))
    worker.tick()
    assert [st for _, st in statuses(runner)] == ["missed", "missed", "ok"]


def test_nothing_before_season_start_or_after_end(tmp_path):
    season = dataclasses.replace(SEASON, start=ny(2027, 1, 5, 9, 50), end=ny(2027, 1, 7, 9, 45))
    runner, worker, _clock = setup(tmp_path, [FakeStrategy(A)], ny(2027, 1, 8, 9, 50), season)
    worker.tick()
    assert statuses(runner) == [("2027-01-06T14:45:00+00:00", "missed")]


def test_slots_ordered_by_time_then_schedule(tmp_path):
    s = FakeStrategy(A, schedules=(market_days("late", time(9, 45)), market_days("early", time(9, 40)),
                                   market_days("same", time(9, 45))))
    _runner, worker, _clock = setup(tmp_path, [s], ny(2027, 1, 4, 9, 50))
    worker.tick()
    assert [c.schedule for c in s.calls] == ["early", "late", "same"]


def test_failure_isolation_in_one_tick(tmp_path, caplog):
    def boom(ctx):
        raise RuntimeError("boom\nline two")

    def llm_down(ctx):
        raise LLMTimeoutError("slow\nmodel")

    a = FakeStrategy(A, action=boom)
    b = FakeStrategy(B, orders=[BUY])
    c = FakeStrategy("trailing-stop", action=llm_down)
    caplog.set_level(logging.INFO, logger="worker")
    runner, worker, clock = setup(tmp_path, [a, b, c], ny(2027, 1, 4, 9, 50))
    worker.tick()
    [ra] = runner.runs(A)
    [rb] = runner.runs(B)
    [rc] = runner.runs("trailing-stop")
    assert (ra["status"], ra["error"]) == ("error", "RuntimeError: boom line two")
    assert rb["status"] == "ok"
    assert runner.run_orders(rb["id"])[0]["status"] == "filled"
    assert (rc["status"], rc["error"]) == ("error", "LLMTimeoutError: slow model")
    led = Ledger(runner.db_path, SEASON, MarketCalendar(), clock)
    assert led.cash(B) < SEASON.starting_cash
    assert led.cash(A) == SEASON.starting_cash
    led.close()
    lines = [r.getMessage() for r in caplog.records if r.name == "worker"]
    assert f"{A} d 2027-01-04T14:45:00+00:00 error RuntimeError: boom line two" in lines
    assert all("\n" not in line for line in lines)


def test_job_that_raises_is_logged_and_others_continue(tmp_path, caplog):
    runner, worker, _clock = setup(tmp_path, [FakeStrategy(A), FakeStrategy(B)], ny(2027, 1, 4, 9, 50))
    real = runner.run_slot

    def run_slot(competitor_id, schedule_name, slot_at):
        if competitor_id == A:
            raise OSError("disk")
        return real(competitor_id, schedule_name, slot_at)

    runner.run_slot = run_slot
    worker.tick()
    worker.tick()
    assert runner.runs(A) == []
    assert len(runner.runs(B)) == 1
    assert any("job for ai-claude-stocks failed" in r.getMessage() for r in caplog.records)


def test_slow_strategy_does_not_delay_others_and_is_skipped(tmp_path):
    entered, release = threading.Event(), threading.Event()

    def slow(ctx):
        entered.set()
        release.wait(10)
        return []

    a = FakeStrategy(A, action=slow)
    b = FakeStrategy(B, schedules=(market_days("d", time(9, 45)), market_days("e", time(9, 50))))
    db = make_db(tmp_path)
    clock = FakeClock(ny(2027, 1, 4, 9, 47))
    runner = make_runner(db, [a, b], clock)
    worker = Worker(runner, runner.registry, SEASON, clock)
    assert isinstance(worker.executor, ThreadPoolExecutor)
    assert worker.executor._max_workers == 2
    try:
        worker.tick()
        assert entered.wait(10)
        deadline = clock_time.monotonic() + 10
        while len(runner.runs(B)) < 1 and clock_time.monotonic() < deadline:
            clock_time.sleep(0.01)
        assert [r["status"] for r in runner.runs(B)] == ["ok"]
        clock.now = ny(2027, 1, 4, 9, 51)
        worker.tick()  # A still running: skipped; B runs its 09:50 slot
        while len(runner.runs(B)) < 2 and clock_time.monotonic() < deadline:
            clock_time.sleep(0.01)
        assert [r["status"] for r in runner.runs(B)] == ["ok", "ok"]
        assert len(a.calls) == 1
    finally:
        release.set()
        worker.shutdown()
    assert [r["status"] for r in runner.runs(A)] == ["ok"]


def test_locked_provider_serialises_calls():
    class Slow:
        calendar = object()

        def __init__(self):
            self.active = 0
            self.most = 0

        def latest_quotes(self, symbols, asset_class):
            self.active += 1
            self.most = max(self.most, self.active)
            clock_time.sleep(0.01)
            self.active -= 1
            return {}

        def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
            return self.latest_quotes(symbols, asset_class)

    inner = Slow()
    locked = LockedProvider(inner)
    assert locked.calendar is inner.calendar
    threads = [threading.Thread(target=locked.latest_quotes, args=(["X"], "stock")) for _ in range(5)]
    threads += [threading.Thread(target=locked.daily_bars, args=(["X"], "stock", None, None)) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert inner.most == 1


# ---- valuations ----

def setup_valued(tmp_path, strategies, now, season=SEASON):
    db = make_db(tmp_path)
    clock = FakeClock(now)
    runner = make_runner(db, strategies, clock, season=season)
    valuer = Valuer(db, season, FreshQuotes(clock), clock)
    worker = Worker(runner, runner.registry, season, clock, executor=SyncExecutor(), valuer=valuer)
    return runner, valuer, worker, clock


def valuations(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT at, trigger, status FROM valuations ORDER BY at").fetchall()
    finally:
        conn.close()


def at16(*day):
    return ny(*day, 16, 0).astimezone(UTC).isoformat()


def test_ticks_across_a_weekend_take_one_snapshot_per_day(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="worker")
    season = dataclasses.replace(SEASON, start=ny(2027, 1, 8, 9, 30))
    runner, _valuer, worker, clock = setup_valued(tmp_path, [], ny(2027, 1, 8, 15, 0), season)
    tick_through(worker, clock, ny(2027, 1, 8, 15, 0), ny(2027, 1, 11, 17, 0))
    assert valuations(runner.db_path) == [(at16(2027, 1, d), "schedule", "ok") for d in (8, 9, 10, 11)]
    lines = [r.getMessage() for r in caplog.records if r.name == "worker"]
    assert f"valuation {at16(2027, 1, 9)} ok" in lines
    assert sum(line.startswith("valuation ") for line in lines) == 4


def test_late_worker_records_earlier_snapshots_missed(tmp_path):
    runner, _valuer, worker, clock = setup_valued(tmp_path, [], ny(2027, 1, 7, 16, 5))
    worker.tick()
    assert valuations(runner.db_path) == [(at16(2027, 1, 4), "schedule", "missed"),
                                          (at16(2027, 1, 5), "schedule", "missed"),
                                          (at16(2027, 1, 6), "schedule", "missed"),
                                          (at16(2027, 1, 7), "schedule", "ok")]
    for minutes in (1, 30, 600):
        clock.now = ny(2027, 1, 7, 16, 5) + timedelta(minutes=minutes)
        worker.tick()
    assert len(valuations(runner.db_path)) == 4


def test_valuation_job_failure_does_not_stop_strategies(tmp_path, caplog):
    s = FakeStrategy(A)
    runner, valuer, worker, clock = setup_valued(tmp_path, [s], ny(2027, 1, 4, 9, 50))
    worker.tick()
    clock.now = ny(2027, 1, 4, 16, 1)

    def boom(at):
        raise sqlite3.OperationalError("disk")

    valuer.snapshot_slot = boom
    worker.tick()
    assert any("valuation job failed" in r.getMessage() for r in caplog.records)
    assert valuations(runner.db_path) == []
    clock.now = ny(2027, 1, 5, 9, 50)
    worker.tick()
    assert [st for _, st in statuses(runner)] == ["ok", "ok"]


def test_due_valuations_failure_is_logged(tmp_path, caplog):
    runner, valuer, worker, _clock = setup_valued(tmp_path, [FakeStrategy(A)], ny(2027, 1, 4, 9, 50))

    def broken():
        raise sqlite3.OperationalError("database is locked")

    valuer.last_scheduled_at = broken
    worker.tick()
    assert any("could not compute due valuations" in r.getMessage() for r in caplog.records)
    assert len(runner.runs(A)) == 1


def test_strategy_failure_does_not_stop_valuations(tmp_path):
    def boom(ctx):
        raise RuntimeError("boom")

    runner, _valuer, worker, clock = setup_valued(tmp_path, [FakeStrategy(A, action=boom)], ny(2027, 1, 4, 9, 50))
    worker.tick()
    real = runner.run_slot
    runner.run_slot = lambda *args: (_ for _ in ()).throw(OSError("disk"))
    clock.now = ny(2027, 1, 4, 16, 1)
    worker.tick()
    runner.run_slot = real
    assert [r["status"] for r in runner.runs(A)] == ["error"]
    assert valuations(runner.db_path) == [(at16(2027, 1, 4), "schedule", "ok")]


def test_valuations_run_with_no_implemented_strategy(tmp_path):
    runner, _valuer, worker, _clock = setup_valued(tmp_path, [], ny(2027, 1, 4, 16, 1))
    assert runner.registry.implemented() == ()
    worker.tick()
    assert valuations(runner.db_path) == [(at16(2027, 1, 4), "schedule", "ok")]


def test_manual_snapshot_at_16_00_is_not_retried(tmp_path):
    runner, valuer, worker, clock = setup_valued(tmp_path, [], ny(2027, 1, 4, 16, 0, 20))
    assert valuer.snapshot_now().status == "ok"
    calls = []
    real = valuer.snapshot_slot
    valuer.snapshot_slot = lambda at: calls.append(at) or real(at)
    for minutes in range(1, 30):
        clock.now = ny(2027, 1, 4, 16, 0) + timedelta(minutes=minutes)
        worker.tick()
    assert calls == []
    assert valuations(runner.db_path) == [(at16(2027, 1, 4), "manual", "ok")]
    clock.now = ny(2027, 1, 5, 16, 3)
    worker.tick()
    assert calls == [ny(2027, 1, 5, 16).astimezone(UTC)]


def test_due_valuations_stop_at_the_season_end(tmp_path):
    season = dataclasses.replace(SEASON, start=ny(2027, 1, 4, 9, 30), end=ny(2027, 1, 5, 12, 0))
    runner, _valuer, worker, clock = setup_valued(tmp_path, [], ny(2027, 1, 5, 12, 5), season)
    worker.tick()
    clock.now = ny(2027, 1, 6, 16, 5)
    worker.tick()
    assert valuations(runner.db_path) == [(at16(2027, 1, 4), "schedule", "missed"),
                                          (ny(2027, 1, 5, 12).astimezone(UTC).isoformat(), "schedule", "ok")]


def test_due_valuations_with_new_york_clock_in_repeated_hour(tmp_path):
    season = dataclasses.replace(SEASON, start=ny(2027, 11, 6, 0, 0))
    _runner, _valuer, worker, _clock = setup_valued(tmp_path, [], ny(2027, 11, 7, 1, 30))
    for fold in (0, 1):
        now = datetime(2027, 11, 7, 1, 30, fold=fold, tzinfo=NEW_YORK)
        assert worker.due_valuations(now) == worker.due_valuations(now.astimezone(UTC))
    worker.season = season
    assert worker.due_valuations(datetime(2027, 11, 7, 1, 30, fold=1, tzinfo=NEW_YORK)) == [
        ny(2027, 11, 6, 16).astimezone(UTC)]


def test_worker_pool_has_a_thread_for_valuations(tmp_path):
    db = make_db(tmp_path)
    clock = FakeClock(ny(2027, 1, 4, 9, 0))
    runner = make_runner(db, [FakeStrategy(A)], clock)
    worker = Worker(runner, runner.registry, SEASON, clock, valuer=Valuer(db, SEASON, FreshQuotes(clock), clock))
    assert worker.executor._max_workers == 2
    worker.shutdown()


# ---- the command line ----

NO_KEYS = {"ALPACA_KEY1": "", "ALPACA_SECRET1": "", "PATH": "/usr/bin:/bin"}


def test_cli_missing_database_exits_2_without_creating(tmp_path):
    path = tmp_path / "missing.db"
    result = subprocess.run([sys.executable, "worker.py", "--db", str(path)], check=False, cwd=ROOT,
                            env=NO_KEYS, capture_output=True, text=True, timeout=60)
    assert result.returncode == 2
    assert "no database" in result.stderr
    assert not path.exists()


def test_cli_season_needs_db():
    result = subprocess.run([sys.executable, "worker.py", "--season", "config/season-dev.toml"], check=False,
                            cwd=ROOT, env=NO_KEYS, capture_output=True, text=True, timeout=60)
    assert result.returncode == 2
    assert result.stderr == "error: --season needs --db\n"


def test_import_starts_nothing():
    code = "import threading, worker; assert threading.active_count() == 1, threading.enumerate()"
    result = subprocess.run([sys.executable, "-c", code], check=False, cwd=ROOT, env=NO_KEYS,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_app_does_not_import_worker_or_runner():
    text = (ROOT / "app.py").read_text()
    assert "worker" not in text and "runner" not in text


def test_cli_starts_lists_competitors_and_stops_on_sigterm(tmp_path):
    db = tmp_path / "dev.db"
    init_season(db, DEV_SEASON)
    proc = subprocess.Popen(
        [sys.executable, "worker.py", "--db", str(db), "--season", "config/season-dev.toml"],
        cwd=ROOT, env={**NO_KEYS, "PYTHONUNBUFFERED": "1"}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        lines = [proc.stdout.readline().strip() for _ in range(3)]
        assert lines[0] == f"season dev, database {db}"
        assert lines[1] == "example-spy implemented"
        assert lines[2].startswith("warning: ALPACA_KEY1 and ALPACA_SECRET1 are not set")
        clock_time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_busy_slot_is_retried_not_skipped(tmp_path):
    s = FakeStrategy(A, schedules=(market_days("d", time(15, 0), time(15, 5)),))
    runner, worker, clock = setup(tmp_path, [s], ny(2027, 1, 4, 15, 6))
    real = runner.run_slot
    calls = []

    def run_slot(*args):
        calls.append(args)
        if len(calls) == 1:
            return RunResult(None, "busy")  # a manual run holds the lock
        return real(*args)

    runner.run_slot = run_slot
    worker.tick()
    assert len(calls) == 1
    assert runner.runs() == []
    clock.now = ny(2027, 1, 4, 15, 7)
    worker.tick()
    assert statuses(runner) == [("2027-01-04T20:00:00+00:00", "ok"), ("2027-01-04T20:05:00+00:00", "ok")]


def test_due_slots_failure_for_one_strategy_does_not_skip_others(tmp_path, caplog):
    runner, worker, _clock = setup(tmp_path, [FakeStrategy(A), FakeStrategy(B)], ny(2027, 1, 4, 9, 50))
    real = worker.due_slots

    def due_slots(competitor_id, now):
        if competitor_id == A:
            raise sqlite3.OperationalError("database is locked")
        return real(competitor_id, now)

    worker.due_slots = due_slots
    worker.tick()
    assert runner.runs(A) == []
    assert len(runner.runs(B)) == 1
    assert any("could not compute due slots for ai-claude-stocks" in r.getMessage() for r in caplog.records)


def test_tick_with_new_york_clock_in_repeated_hour(tmp_path):
    s = FakeStrategy(A, schedules=(every_day("c", 30),))
    season = dataclasses.replace(SEASON, start=ny(2027, 11, 7, 0, 0))
    runner, worker, _clock = setup(tmp_path, [s], datetime(2027, 11, 7, 1, 35, fold=1, tzinfo=NEW_YORK), season)
    worker.tick()
    # Up to 06:35Z: 04:00..05:30Z are over 15 minutes late; 06:30Z is not a slot (second 01:30).
    assert [st for _, st in statuses(runner)] == ["missed"] * 4
    assert s.calls == []


def _cli(*argv):
    return subprocess.run([sys.executable, "worker.py", *argv], check=False, cwd=ROOT, env=NO_KEYS,
                          capture_output=True, text=True, timeout=60)


def test_cli_mismatched_db_and_season_exits_2(tmp_path):
    db = make_db(tmp_path)
    result = _cli("--db", str(db), "--season", "config/season-dev.toml")
    assert result.returncode == 2
    assert f"error: database {db} has no competitor 'example-spy'; check --db and --season" in result.stderr
    names = {r[0] for r in sqlite3.connect(db).execute("SELECT name FROM sqlite_master")}
    assert "runs" not in names


def test_cli_bad_season_file_or_db_exits_2(tmp_path):
    db = make_db(tmp_path)
    result = _cli("--db", str(db), "--season", str(tmp_path / "none.toml"))
    assert result.returncode == 2
    assert result.stderr.startswith("error: ")
    junk = tmp_path / "junk.db"
    junk.write_text("not sqlite")
    result = _cli("--db", str(junk), "--season", "config/season-dev.toml")
    assert result.returncode == 2
    assert "Traceback" not in result.stderr


def test_main_bad_models_file_exits_2(tmp_path, monkeypatch, capsys):
    import worker

    db = make_db(tmp_path)
    junk = tmp_path / "junk.toml"
    junk.write_text("[slots.claude]\nprovider = 5\n")
    for path in (tmp_path / "none.toml", junk):
        monkeypatch.setattr(worker, "MODELS_FILE", path)
        assert worker.main(["--db", str(db), "--season", str(ROOT / "config" / "season.toml")]) == 2
        err = capsys.readouterr().err.splitlines()
        assert len(err) == 1 and err[0].startswith("error: ")
        assert str(path) in err[0]


def test_main_schema_version_mismatch_exits_2(tmp_path, capsys):
    db = make_db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    assert main(["--db", str(db), "--season", str(ROOT / "config" / "season.toml")]) == 2
    err = capsys.readouterr().err.splitlines()
    assert err == ["error: database schema version is 99, this code expects 1"]
