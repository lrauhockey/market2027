"""The test season: init, reset, the worker lock, keep-awake, ops, report and late strategies."""
import dataclasses
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
import worker
from engine.ledger import Ledger, connect
from engine.registry import build_registry
from engine.runner import Runner
from engine.schedule import market_days
from engine.season import (
    Competitor,
    SeasonRefused,
    init_season,
    init_test_season,
    load_season,
    reset_test_season,
    season_paths,
    season_toml,
    worker_lock,
    worker_lock_holder,
)
from engine.strategy import Order
from marketdata.calendar import NEW_YORK, MarketCalendar
from scripts import ops
from scripts import season as season_cmd
from tests.runner_fakes import (
    ROOT,
    A,
    B,
    FakeClock,
    FakeStrategy,
    FreshQuotes,
    SyncExecutor,
)

REAL_FILE = ROOT / "config" / "season.toml"
NOW = datetime(2026, 12, 1, 14, 7, 42, 123456, tzinfo=UTC)  # 09:07:42 in New York
BUY = Order("XYZ", "stock", "buy", quantity=10)
COUNTED = ("cash", "positions", "orders", "fills", "runs")


def ny(*args):
    return datetime(*args, tzinfo=NEW_YORK)


@pytest.fixture
def paths(tmp_path, monkeypatch):
    """season_paths pointing into tmp_path; the real season file is the committed one."""
    data = tmp_path / "data"
    data.mkdir()
    table = {"test": (data / "season-test.toml", data / "test.db"), "real": (REAL_FILE, data / "season.db")}

    def fake(name):
        if name not in table:
            raise ValueError(name)
        return table[name]

    for module in (season_cmd, ops, worker):
        monkeypatch.setattr(module, "season_paths", fake)
    monkeypatch.setattr(config, "SEASON", "test")
    return SimpleNamespace(data=data, file=table["test"][0], db=table["test"][1], real_db=table["real"][1])


def snapshot(folder):
    return {p.relative_to(folder): p.read_bytes() if p.is_file() else None for p in sorted(folder.rglob("*"))}


def counts(db):
    conn = sqlite3.connect(db)
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in COUNTED}
    finally:
        conn.close()


def record_fill_and_run(db, season, clock):
    """One ok scheduled run of B that buys XYZ, and a manual dry run of A that fails."""
    def boom(ctx):
        raise RuntimeError("bad\nreply")

    strategies = [FakeStrategy(B, orders=[BUY]), FakeStrategy(A, action=boom)]
    registry = build_registry(season, {s.id: (lambda s=s: s) for s in strategies})
    runner = Runner(db, season, registry, FreshQuotes(clock), clock)
    slot = ny(2026, 12, 1, 9, 45)
    assert runner.run_slot(B, "d", slot).status == "ok"
    assert runner.run_now(A).status == "error"
    return runner


# ---- season files ----

def test_season_paths():
    assert season_paths("real") == (ROOT / "config" / "season.toml", ROOT / "data" / "season.db")
    assert season_paths("test") == (ROOT / "data" / "season-test.toml", ROOT / "data" / "test.db")
    assert season_paths("dev") == (ROOT / "config" / "season-dev.toml", ROOT / "data" / "dev.db")
    assert len({season_paths(name)[1] for name in ("dev", "test", "real")}) == 3
    with pytest.raises(ValueError, match="use dev, test or real"):
        season_paths("prod")


def test_season_toml_round_trips_real_season(tmp_path):
    real = load_season(REAL_FILE)
    path = tmp_path / "s.toml"
    path.write_text(season_toml(real), encoding="utf-8")
    assert load_season(path) == real


def test_season_toml_round_trips_awkward_names(tmp_path):
    odd = 'quote " back \\ tab \t new\nline café 東京 \U0001F680 del \x7f'
    season = dataclasses.replace(
        load_season(REAL_FILE), name=odd,
        competitors=(Competitor("x-1", odd, "stocks", odd + "\\"),),
        slippage_bps={"stock": 5, "odd key": 2.5},
    )
    path = tmp_path / "s.toml"
    path.write_text(season_toml(season), encoding="utf-8")
    assert load_season(path) == season


# ---- init ----

def test_init_test_creates_database_and_season_file(paths):
    real = load_season(REAL_FILE)
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    test = load_season(paths.file)
    assert test == dataclasses.replace(real, name="test", start=ny(2026, 12, 1, 9, 7), end=real.start)
    assert test.end == ny(2027, 1, 4, 9, 30)
    led = Ledger(paths.db, test, MarketCalendar(), lambda: NOW)
    for c in real.competitors:
        assert led.cash(c.id) == Decimal("100000.00")
    led.close()
    assert len(real.competitors) == 10


def test_second_init_refuses_and_changes_nothing(paths):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    before = snapshot(paths.data)
    with pytest.raises(SeasonRefused, match=r"already initialised \(.*\): use reset"):
        init_test_season(paths.file, paths.db, REAL_FILE, NOW + timedelta(days=1))
    assert snapshot(paths.data) == before


def test_init_with_only_season_file_refuses(paths):
    paths.file.write_text("x")
    with pytest.raises(SeasonRefused, match="already initialised"):
        init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    assert not paths.db.exists() and paths.file.read_text() == "x"


@pytest.mark.parametrize("now", [ny(2027, 1, 4, 9, 30), datetime(2027, 1, 4, 14, 30, tzinfo=UTC),
                                 ny(2027, 2, 1, 12, 0)])
def test_init_at_or_after_real_start_creates_nothing(paths, now):
    with pytest.raises(SeasonRefused, match="real season starts"):
        init_test_season(paths.file, paths.db, REAL_FILE, now)
    assert snapshot(paths.data) == {}


def test_init_just_before_real_start_works(paths):
    init_test_season(paths.file, paths.db, REAL_FILE, ny(2027, 1, 4, 9, 29, 59))
    assert load_season(paths.file).start == ny(2027, 1, 4, 9, 29)


def test_failed_database_init_removes_season_file(paths, monkeypatch):
    import engine.season

    def broken(db_path, season):
        raise OSError("disk full")

    monkeypatch.setattr(engine.season, "init_season", broken)
    with pytest.raises(OSError):
        init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    assert not paths.file.exists()


def test_season_init_command_test_and_real(paths, monkeypatch):
    out = []
    assert season_cmd.main(["init"], out.append, lambda: NOW) == 0
    assert out == [(f"initialised season test: database {paths.db}, season file {paths.file},"
                   " start 2026-12-01 09:07 ET")]
    out.clear()
    assert season_cmd.main(["init"], out.append, lambda: NOW) == 1
    assert out[0].startswith("error: season test is already initialised")
    monkeypatch.setattr(config, "SEASON", "real")
    out.clear()
    assert season_cmd.main(["init"], out.append, lambda: NOW) == 0
    assert out == [(f"initialised season 2027: database {paths.real_db}, season file {REAL_FILE},"
                   " start 2027-01-04 09:30 ET")]
    out.clear()
    assert season_cmd.main(["init"], out.append, lambda: NOW) == 1
    assert out[0].startswith("error: season database already exists")


# ---- reset ----

def test_reset_archives_old_data_and_starts_fresh(paths):
    old = init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    clock = FakeClock(ny(2026, 12, 1, 9, 50))
    runner = record_fill_and_run(paths.db, old, clock)
    led = Ledger(paths.db, old, MarketCalendar(), clock)
    b_cash = led.cash(B)
    [fill] = led.fills(B)
    led.close()
    runs = runner.runs()
    assert b_cash < old.starting_cash and len(runs) == 2

    later = datetime(2026, 12, 9, 15, 0, 1, tzinfo=UTC)
    archive, new = reset_test_season("test", paths.file, paths.db, REAL_FILE, paths.real_db, later)
    assert archive == paths.data / "archive" / "test-20261209T150001Z.db"
    old_led = Ledger(archive, old, MarketCalendar(), clock)
    assert old_led.cash(B) == b_cash
    assert old_led.cash(A) == old.starting_cash
    assert old_led.fills(B) == [fill]
    old_led.close()
    old_runner = Runner(archive, old, build_registry(old, {}), None, clock)
    assert old_runner.runs() == runs
    assert load_season(archive.with_suffix(".toml")).start == ny(2026, 12, 1, 9, 7)

    assert new.start == ny(2026, 12, 9, 10, 0)
    assert load_season(paths.file) == new
    new_led = Ledger(paths.db, new, MarketCalendar(), clock)
    assert new_led.cash(B) == new.starting_cash and new_led.fills(B) == []
    new_led.close()
    for suffix in ("-wal", "-shm"):
        assert not os.path.exists(f"{paths.db}{suffix}")
    assert "runs" not in {r[0] for r in sqlite3.connect(paths.db).execute("SELECT name FROM sqlite_master")}


def test_reset_leaves_no_side_files_a_crash_left(paths):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    clock = FakeClock(ny(2026, 12, 1, 9, 50))
    record_fill_and_run(paths.db, load_season(paths.file), clock)
    # Side files a process killed with the database open left beside it.
    conn = connect(paths.db)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute("UPDATE cash SET cash_cents = cash_cents - 1 WHERE competitor_id = ?", (A,))
    wal = Path(f"{paths.db}-wal").read_bytes()
    shm = Path(f"{paths.db}-shm").read_bytes()
    conn.close()
    Path(f"{paths.db}-wal").write_bytes(wal)
    Path(f"{paths.db}-shm").write_bytes(shm)
    archive, _new = reset_test_season("test", paths.file, paths.db, REAL_FILE, paths.real_db, NOW)
    for suffix in ("-wal", "-shm"):
        assert not os.path.exists(f"{paths.db}{suffix}")
    led = Ledger(archive, load_season(archive.with_suffix(".toml")), MarketCalendar(), clock)
    assert led.cash(A) == Decimal("99999.99")
    led.close()


def _refused(paths, before_extra=None, *, name="test", db=None, real_db=None, match):
    folder = paths.data
    before = snapshot(folder)
    with pytest.raises(SeasonRefused, match=match):
        reset_test_season(name, paths.file, db or paths.db, REAL_FILE, real_db or paths.real_db, NOW)
    assert snapshot(folder) == before
    assert not (folder / "archive").exists() or before_extra


def test_reset_refuses_real_season(paths):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    _refused(paths, name="real", match="reset only works on the test season")


def test_reset_refuses_the_real_database_path(paths):
    init_season(paths.real_db, load_season(REAL_FILE))
    _refused(paths, db=paths.real_db, match="is the real season database")
    _refused(paths, db=paths.data / "none" / ".." / "season.db", match="is the real season database")


def test_reset_refuses_a_symlink_to_the_real_database(paths):
    init_season(paths.real_db, load_season(REAL_FILE))
    os.symlink(paths.real_db, paths.db)
    _refused(paths, match="is the real season database")
    hard = paths.data / "hard.db"
    os.link(paths.real_db, hard)
    _refused(paths, db=hard, match="is the real season database")


def test_reset_refuses_while_a_worker_holds_the_lock(paths):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    fd = worker_lock(paths.db)
    try:
        _refused(paths, match=rf"a worker is running on .* \(pid {os.getpid()}\)")
    finally:
        os.close(fd)


def test_reset_refuses_with_no_test_database(paths):
    _refused(paths, match="nothing to reset")
    assert snapshot(paths.data) == {}


def test_reset_refuses_a_taken_archive_name(paths):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    (paths.data / "archive").mkdir()
    (paths.data / "archive" / "test-20261201T140742Z.toml").write_text("taken")
    _refused(paths, True, match="already exists")


def test_reset_holds_the_worker_lock(paths, monkeypatch):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    import engine.season

    seen = []
    real_init = engine.season.init_test_season

    def spy(*args):
        seen.append(worker_lock_holder(paths.db))
        return real_init(*args)

    monkeypatch.setattr(engine.season, "init_test_season", spy)
    reset_test_season("test", paths.file, paths.db, REAL_FILE, paths.real_db, NOW)
    assert seen == [(True, os.getpid())]
    assert worker_lock_holder(paths.db) == (False, None)


def test_reset_command(paths, monkeypatch):
    out = []
    assert season_cmd.main(["reset"], out.append, lambda: NOW) == 1
    assert out[0].startswith("error: nothing to reset")
    season_cmd.main(["init"], out.append, lambda: NOW)
    out.clear()
    later = NOW + timedelta(hours=1)
    assert season_cmd.main(["reset"], out.append, lambda: later) == 0
    assert out == [f"archived {paths.db} to {paths.data / 'archive' / 'test-20261201T150742Z.db'}",
                   (f"initialised season test: database {paths.db}, season file {paths.file},"
                   " start 2026-12-01 10:07 ET")]


def test_reset_command_refuses_real_season(paths, monkeypatch):
    init_season(paths.real_db, load_season(REAL_FILE))
    before = snapshot(paths.data)
    monkeypatch.setattr(config, "SEASON", "real")
    out = []
    assert season_cmd.main(["reset"], out.append, lambda: NOW) == 1
    assert out == ["error: reset only works on the test season; the real season database is never reset"]
    assert snapshot(paths.data) == before


def test_season_command_bad_arguments_exit_2():
    for argv in ([], ["bogus"], ["report", "--season", "x.toml"]):
        with pytest.raises(SystemExit) as exc:
            season_cmd.main(argv, lambda line: None)
        assert exc.value.code == 2


# ---- worker ----

class Stop(Exception):
    pass


def run_worker_main(monkeypatch, argv, keep_awake=None):
    """worker.main with no market data and no real signal handlers; keep_awake stops the loop."""
    handlers = {}
    calls = []
    monkeypatch.setattr(worker.signal, "signal", lambda signum, fn: handlers.__setitem__(signum, fn))
    monkeypatch.setattr(worker, "build_market_data", lambda clock, out=print: FreshQuotes(clock))

    def fake_keep_awake(out=print):
        calls.append(out)
        handlers[worker.signal.SIGTERM]()  # stop before the first tick

    monkeypatch.setattr(worker, "keep_awake", keep_awake or fake_keep_awake)
    return worker.main(argv), calls


def test_worker_uses_active_season(paths, monkeypatch, capsys):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    code, calls = run_worker_main(monkeypatch, [])
    assert code == 0 and len(calls) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"season test, database {paths.db}"
    assert worker_lock_holder(paths.db) == (False, None)


def test_worker_season_needs_db(paths, monkeypatch, capsys):
    code, calls = run_worker_main(monkeypatch, ["--season", str(REAL_FILE)])
    assert code == 2 and calls == []
    assert capsys.readouterr().err.splitlines() == ["error: --season needs --db"]


def test_worker_missing_active_database(paths, monkeypatch, capsys):
    code, calls = run_worker_main(monkeypatch, [])
    assert code == 2 and calls == []
    assert capsys.readouterr().err.splitlines() == [
        f"error: no database at {paths.db}: run venv/bin/python scripts/season.py init"]
    assert snapshot(paths.data) == {}


def test_second_worker_is_refused(paths, monkeypatch, capsys):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    fd = worker_lock(paths.db)
    try:
        code, calls = run_worker_main(monkeypatch, ["--db", str(paths.db), "--season", str(paths.file)])
    finally:
        os.close(fd)
    assert code == 2 and calls == []
    captured = capsys.readouterr()
    assert captured.err.splitlines() == [f"error: another worker is running on {paths.db} (pid {os.getpid()})"]
    assert captured.out == ""
    tables = {r[0] for r in sqlite3.connect(paths.db).execute("SELECT name FROM sqlite_master")}
    assert "runs" not in tables


def test_worker_lock_from_another_process_is_refused(paths, monkeypatch, capsys):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    code = ("import sys, time; from engine.season import worker_lock; fd = worker_lock(sys.argv[1]);"
            " print('locked', flush=True); time.sleep(30)")
    proc = subprocess.Popen([sys.executable, "-c", code, str(paths.db)], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "locked"
        assert worker_lock(paths.db) is None
        assert worker_lock_holder(paths.db) == (True, proc.pid)
        assert run_worker_main(monkeypatch, [])[0] == 2
        assert f"(pid {proc.pid})" in capsys.readouterr().err
    finally:
        proc.kill()
        proc.wait()
    fd = worker_lock(paths.db)
    assert fd is not None
    os.close(fd)


def test_keep_awake_starts_caffeinate_for_this_process(monkeypatch):
    started = []
    monkeypatch.setattr(worker.shutil, "which", lambda name: "/usr/bin/caffeinate" if name == "caffeinate" else None)
    monkeypatch.setattr(worker.subprocess, "Popen", lambda argv, **kw: started.append(argv) or "proc")
    out = []
    assert worker.keep_awake(out.append) == "proc"
    assert started == [["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())]]
    assert out == ["keeping the Mac awake with caffeinate"]


def test_keep_awake_warns_without_caffeinate(monkeypatch):
    monkeypatch.setattr(worker.shutil, "which", lambda name: None)
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **kw: pytest.fail("no caffeinate to start"))
    out = []
    assert worker.keep_awake(out.append) is None
    assert out == ["warning: caffeinate not found: the Mac may sleep while the worker runs"]


def test_worker_keeps_awake_once_after_setup(paths, monkeypatch, capsys):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    monkeypatch.setattr(worker.shutil, "which", lambda name: None)
    handlers = {}

    def keep_awake(out=print):
        worker_keep_awake(out)
        handlers[worker.signal.SIGTERM]()

    worker_keep_awake = worker.keep_awake
    monkeypatch.setattr(worker.signal, "signal", lambda signum, fn: handlers.__setitem__(signum, fn))
    monkeypatch.setattr(worker, "build_market_data", lambda clock, out=print: FreshQuotes(clock))
    monkeypatch.setattr(worker, "keep_awake", keep_awake)
    assert worker.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines.count("warning: caffeinate not found: the Mac may sleep while the worker runs") == 1
    assert lines.index("warning: caffeinate not found: the Mac may sleep while the worker runs") > lines.index(
        "congress implemented")


def test_worker_setup_error_does_not_keep_awake(paths, monkeypatch, capsys):
    init_season(paths.db, load_season(ROOT / "config" / "season-dev.toml"))
    code, calls = run_worker_main(monkeypatch, ["--db", str(paths.db), "--season", str(REAL_FILE)])
    assert code == 2 and calls == []
    assert worker_lock_holder(paths.db) == (False, None)


# ---- ops ----

class FakeProc:
    def __init__(self, pid, code=None):
        self.pid = pid
        self.code = code

    def poll(self):
        return self.code


class FakeSystem:
    def __init__(self, exit_code=None):
        self.spawned = []
        self.signals = []
        self.procs = {}  # pid -> command line of a live process
        self.exit_code = exit_code
        self.now = 0.0
        self.on_terminate = lambda pid: self.procs.pop(pid, None)

    def spawn(self, argv, cwd, log_path):
        self.spawned.append((argv, cwd, log_path))
        pid = 1000 + len(self.spawned)
        if self.exit_code is None:
            self.procs[pid] = " ".join(argv)
        return FakeProc(pid, self.exit_code)

    def alive(self, pid):
        return pid in self.procs

    def command(self, pid):
        return self.procs.get(pid, "")

    def terminate(self, pid):
        self.signals.append(pid)
        self.on_terminate(pid)

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


def run_ops(root, system, *argv):
    out = []
    code = ops.main(list(argv), out.append, system, root)
    return code, out


def test_ops_start_worker_refused_when_lock_held(paths, tmp_path):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    system = FakeSystem()
    fd = worker_lock(paths.db)
    try:
        code, out = run_ops(tmp_path, system, "start", "worker")
    finally:
        os.close(fd)
    assert code == 1
    assert out == [f"error: a worker is already running (pid {os.getpid()})"]
    assert system.spawned == []


def test_ops_start_worker_refused_without_database(paths, tmp_path):
    system = FakeSystem()
    code, out = run_ops(tmp_path, system, "start", "worker")
    assert code == 1
    assert out == ["error: season test is not initialised: run venv/bin/python scripts/season.py init"]
    assert system.spawned == []


def test_ops_start_both_spawns_app_then_worker(paths, tmp_path):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    system = FakeSystem()
    code, out = run_ops(tmp_path, system, "start", "--port", "5170")
    assert code == 0
    python = str(tmp_path / "venv" / "bin" / "python")
    assert system.spawned == [
        ([python, "app.py", "--port", "5170"], tmp_path, tmp_path / "logs" / "app.log"),
        ([python, "worker.py"], tmp_path, tmp_path / "logs" / "worker.log"),
    ]
    assert (tmp_path / "data" / "run" / "app.pid").read_text() == "1001\n"
    assert out[0].startswith("started app (pid 1001)") and out[1].startswith("started worker (pid 1002)")
    assert system.now == 2 * ops.START_WAIT_SECONDS
    code, out = run_ops(tmp_path, system, "start", "app")
    assert code == 1 and out == ["error: the app is already running (pid 1001)"]
    assert len(system.spawned) == 2


def test_ops_start_reports_a_process_that_exits(paths, tmp_path):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    system = FakeSystem(exit_code=2)
    code, out = run_ops(tmp_path, system, "start")
    assert code == 1
    assert out == [f"error: app exited with code 2, see {tmp_path / 'logs' / 'app.log'}",
                   f"error: worker exited with code 2, see {tmp_path / 'logs' / 'worker.log'}"]
    assert not (tmp_path / "data" / "run" / "app.pid").exists()


def test_ops_stale_app_pid_file_is_removed(paths, tmp_path):
    pid_file = tmp_path / "data" / "run" / "app.pid"
    pid_file.parent.mkdir(parents=True)
    system = FakeSystem()
    system.procs[4242] = "/bin/zsh"  # the pid was reused by another program
    for text in ("4242\n", "999\n", "junk"):
        pid_file.write_text(text)
        code, out = run_ops(tmp_path, system, "stop", "app")
        assert code == 0 and out == ["app is not running"]
        assert not pid_file.exists()
    assert system.signals == []


def test_ops_stop_signals_only_verified_processes(paths, tmp_path):
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    system = FakeSystem()
    pid_file = tmp_path / "data" / "run" / "app.pid"
    pid_file.parent.mkdir(parents=True)
    pid_file.write_text("555\n")
    system.procs[555] = f"{tmp_path}/venv/bin/python app.py --port 5080"
    fd = worker_lock(paths.db)
    system.on_terminate = lambda pid: os.close(fd) if pid == os.getpid() else system.procs.pop(pid)
    code, out = run_ops(tmp_path, system, "stop")
    assert code == 0
    assert out == [f"stopped worker (pid {os.getpid()})", "stopped app (pid 555)"]
    assert system.signals == [os.getpid(), 555]
    assert not pid_file.exists()
    code, out = run_ops(tmp_path, system, "stop")
    assert code == 0 and out == ["worker is not running", "app is not running"]
    assert system.signals == [os.getpid(), 555]


def test_ops_stop_never_kills_a_process_that_keeps_running(paths, tmp_path):
    pid_file = tmp_path / "data" / "run" / "app.pid"
    pid_file.parent.mkdir(parents=True)
    pid_file.write_text("555\n")
    system = FakeSystem()
    system.procs[555] = "python app.py"
    system.on_terminate = lambda pid: None
    code, out = run_ops(tmp_path, system, "stop", "app")
    assert code == 1
    assert out == ["app (pid 555) is still stopping"]
    assert system.signals == [555]
    assert system.now >= ops.STOP_WAIT_SECONDS
    assert pid_file.exists()


def test_ops_never_sends_sigkill():
    text = (ROOT / "scripts" / "ops.py").read_text()
    assert "SIGKILL" not in text.replace("never SIGKILL", "")


def test_ops_status(paths, tmp_path):
    system = FakeSystem()
    code, out = run_ops(tmp_path, system, "status")
    assert code == 0
    assert out == ["active season test is not initialised", "app stopped", "worker stopped"]
    init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    run_ops(tmp_path, system, "start", "app")
    fd = worker_lock(paths.db)
    try:
        code, out = run_ops(tmp_path, system, "status")
    finally:
        os.close(fd)
    assert out == [f"active season test, database {paths.db}, start 2026-12-01 09:07 ET",
                   "app running (pid 1001)", f"worker running (pid {os.getpid()})"]


def test_ops_bad_arguments_exit_2(paths, tmp_path):
    for argv in ([], ["restart"], ["start", "db"], ["start", "--port", "x"], ["start", "--port", "0"]):
        with pytest.raises(SystemExit) as exc:
            ops.main(argv, lambda line: None, FakeSystem(), tmp_path)
        assert exc.value.code == 2


# ---- report ----

def test_report_prints_each_competitor_and_changes_nothing(paths):
    season = init_test_season(paths.file, paths.db, REAL_FILE, NOW)
    clock = FakeClock(ny(2026, 12, 1, 9, 50))
    runner = record_fill_and_run(paths.db, season, clock)
    before = counts(paths.db)
    out = []
    assert season_cmd.main(["report"], out.append, clock) == 0
    assert counts(paths.db) == before
    assert all("\n" not in line for line in out)
    [run_a] = runner.runs(A)
    [run_b] = runner.runs(B)
    led = Ledger(paths.db, season, MarketCalendar(), clock)
    [fill] = led.fills(B)
    [pos] = led.positions(B)
    b_cash = led.cash(B)
    led.close()
    assert out[:5] == [
        f"{A} implemented cash $100000.00",
        "  no positions",
        "  no fills",
        f"  run {run_a['id']} d manual error 0 orders RuntimeError: bad reply",
        "ai-openai-stocks implemented cash $100000.00",
    ]
    i = out.index(f"{B} implemented cash ${b_cash}")
    assert out[i + 1:i + 4] == [
        f"  position XYZ stock 10 cost ${pos['cost_basis']}",
        f"  fill {fill['filled_at']} buy XYZ 10 @ {fill['price']}",
        f"  run {run_b['id']} d 2026-12-01T14:45:00+00:00 ok 1 orders",
    ]
    assert out[i + 4:] == []  # oversold is the last competitor
    assert "ai-claude-crypto implemented cash $100000.00" in out
    assert "congress implemented cash $100000.00" in out
    assert "wheel implemented cash $100000.00" in out
    ids = [line.split()[0] for line in out if not line.startswith("  ")]
    assert ids == [c.id for c in season.competitors]
    assert b_cash == Decimal("100000.00") - pos["cost_basis"]


def test_report_shows_five_newest_fills_and_runs(paths):
    season = init_test_season(paths.file, paths.db, REAL_FILE, ny(2026, 12, 1, 9, 0))
    clock = FakeClock(ny(2026, 12, 1, 9, 0))
    s = FakeStrategy(B, schedules=(market_days("d", time(9, 45)),), orders=[BUY])
    registry = build_registry(season, {B: lambda: s})
    runner = Runner(paths.db, season, registry, FreshQuotes(clock), clock)
    for day in (1, 2, 3, 4, 7, 8, 9):
        clock.now = ny(2026, 12, day, 9, 46)
        assert runner.run_slot(B, "d", ny(2026, 12, day, 9, 45)).status == "ok"
    out = []
    assert season_cmd.main(["report", "--db", str(paths.db), "--season", str(paths.file)], out.append, clock) == 0
    i = out.index(next(line for line in out if line.startswith(f"{B} ")))
    block = out[i + 1:]
    assert len([line for line in block if line.startswith("  fill ")]) == 5
    runs = [line for line in block if line.startswith("  run ")]
    assert [line.split()[3][:10] for line in runs] == [f"2026-12-0{d}" for d in (9, 8, 7, 4, 3)]
    fills = [line.split()[1][:10] for line in block if line.startswith("  fill ")]
    assert fills == [f"2026-12-0{d}" for d in (9, 8, 7, 4, 3)]


def test_report_missing_database_exits_2(paths):
    out = []
    assert season_cmd.main(["report"], out.append) == 2
    assert out == [f"error: no database at {paths.db}: run venv/bin/python scripts/season.py init"]
    out.clear()
    assert season_cmd.main(["report", "--db", str(paths.data / "none.db")], out.append) == 2
    assert out == [f"error: no database at {paths.data / 'none.db'}"]
    assert snapshot(paths.data) == {}


def test_report_mismatched_season_exits_2(paths):
    init_season(paths.db, load_season(ROOT / "config" / "season-dev.toml"))
    out = []
    assert season_cmd.main(["report", "--db", str(paths.db)], out.append) == 2
    assert len(out) == 1 and out[0].startswith("error: ")


# ---- strategies that arrive later ----

def test_late_strategy_starts_trading_without_reset(paths):
    season = init_test_season(paths.file, paths.db, REAL_FILE, ny(2026, 12, 1, 9, 0))
    season = load_season(paths.file)
    clock = FakeClock(ny(2026, 12, 1, 9, 50))
    a = FakeStrategy(A)
    first = build_registry(season, {A: lambda: a})
    runner = Runner(paths.db, season, first, FreshQuotes(clock), clock)
    worker.Worker(runner, first, season, clock, executor=SyncExecutor()).tick()
    assert [r["status"] for r in runner.runs(A)] == ["ok"]

    # Later: the clone is updated with B's strategy and the worker restarted, with no reset.
    clock.now = ny(2026, 12, 3, 9, 50)
    b = FakeStrategy(B, orders=[BUY])
    second = build_registry(season, {A: lambda: a, B: lambda: b})
    runner = Runner(paths.db, season, second, FreshQuotes(clock), clock)
    worker.Worker(runner, second, season, clock, executor=SyncExecutor()).tick()
    runs_b = list(reversed(runner.runs(B)))
    assert [(r["slot_at"][:10], r["status"]) for r in runs_b] == [
        ("2026-12-01", "missed"), ("2026-12-02", "missed"), ("2026-12-03", "ok")]
    assert [o["status"] for o in runner.run_orders(runs_b[-1]["id"])] == ["filled"]
    assert [r["status"] for r in reversed(runner.runs(A))] == ["ok", "missed", "ok"]
    assert len(b.calls) == 1


# ---- config ----

def run_config(tmp_path, env):
    # A copy of config.py in a folder with no .env, so only the environment given here counts.
    shutil.copy(ROOT / "config.py", tmp_path / "config.py")
    return subprocess.run([sys.executable, "-c", "import config; print(config.SEASON)"], check=False,
                          cwd=tmp_path, env={**env, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)


@pytest.mark.parametrize("value, ok", [("bogus", False), ("TEST", False), ("", False), ("prod", False),
                                       ("test", True), ("real", True), ("dev", True)])
def test_config_season_values(value, ok, tmp_path):
    result = run_config(tmp_path, {"SEASON": value})
    if ok:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == value
    else:
        assert result.returncode != 0
        assert "RuntimeError: SEASON must be dev, test or real" in result.stderr


def test_config_season_defaults_to_real(tmp_path):
    result = run_config(tmp_path, {})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "real"
