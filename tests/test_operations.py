"""Operations: the worker's daily backup and heartbeat, SEASON=dev, and the LaunchAgent."""
import dataclasses
import logging
import os
import plistlib
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
import worker
from app import create_app
from blueprints.leaderboard import routes
from engine.backup import Backups, backup, backup_time, latest_backup
from engine.season import heartbeat_path, init_season, load_season
from engine.valuation import Valuer
from marketdata.calendar import NEW_YORK
from scripts import ops
from scripts import season as season_cmd
from tests.runner_fakes import (
    ROOT,
    SEASON,
    A,
    FakeClock,
    FakeStrategy,
    FreshQuotes,
    SyncExecutor,
    make_runner,
)
from tests.test_test_run import FakeSystem, run_ops, snapshot

DEV_FILE = ROOT / "config" / "season-dev.toml"


def ny(*args):
    return datetime(*args, tzinfo=NEW_YORK)


# ---- the worker's daily backup (AC 7) ----

class Setup:
    def __init__(self, tmp_path, now, strategies=(), season=SEASON, valuer=False, backups=None):
        self.season_file = tmp_path / "season.toml"
        self.season_file.write_text((ROOT / "config" / "season.toml").read_text())
        self.db = tmp_path / "season.db"
        init_season(self.db, season)
        self.clock = FakeClock(now)
        self.runner = make_runner(self.db, list(strategies), self.clock, season=season)
        self.backups = backups or Backups(self.db, self.season_file, season)
        valuer = Valuer(self.db, season, FreshQuotes(self.clock), self.clock) if valuer else None
        self.worker = worker.Worker(self.runner, self.runner.registry, season, self.clock, executor=SyncExecutor(),
                                    valuer=valuer, backups=self.backups)

    def tick_at(self, at):
        self.clock.now = at
        self.worker.tick()

    def made(self):
        folder = self.db.parent / "backups"
        return sorted(backup_time(p) for p in folder.glob("*.db")) if folder.exists() else []


def test_daily_backup_at_17_00(tmp_path):
    s = Setup(tmp_path, ny(2027, 1, 4, 9, 0))
    for at in (ny(2027, 1, 4, 9, 0), ny(2027, 1, 4, 12, 0), ny(2027, 1, 4, 16, 59, 59)):
        s.tick_at(at)
    assert s.made() == []  # nothing before the first 17:00 ET
    s.tick_at(ny(2027, 1, 4, 17, 0))
    assert s.made() == [ny(2027, 1, 4, 17, 0)]
    for at in (ny(2027, 1, 4, 17, 15), ny(2027, 1, 4, 23, 59), ny(2027, 1, 5, 9, 0), ny(2027, 1, 5, 16, 59)):
        s.tick_at(at)
    assert len(s.made()) == 1  # none again that day
    s.tick_at(ny(2027, 1, 5, 17, 0, 15))
    assert s.made() == [ny(2027, 1, 4, 17, 0), ny(2027, 1, 5, 17, 0, 15)]


def test_no_backup_before_the_first_17_00_of_the_season(tmp_path):
    late = dataclasses.replace(SEASON, start=ny(2027, 1, 4, 17, 30))
    s = Setup(tmp_path, ny(2027, 1, 4, 18, 0), season=late)
    s.tick_at(ny(2027, 1, 4, 18, 0))
    s.tick_at(ny(2027, 1, 5, 16, 0))
    assert s.made() == []
    s.tick_at(ny(2027, 1, 5, 17, 0))
    assert len(s.made()) == 1


def test_a_worker_started_after_missed_days_takes_one_backup(tmp_path):
    early = dataclasses.replace(SEASON, start=ny(2027, 1, 1, 0, 0))
    s = Setup(tmp_path, ny(2027, 1, 3, 17, 0), season=early)
    backup(s.db, s.season_file, early, ny(2027, 1, 3, 17, 0))
    s.tick_at(ny(2027, 1, 5, 9, 0))
    assert s.made() == [ny(2027, 1, 3, 17, 0), ny(2027, 1, 5, 9, 0)]
    for minutes in (1, 11, 30):
        s.tick_at(ny(2027, 1, 5, 9, 0) + timedelta(minutes=minutes))
    assert len(s.made()) == 2


def test_a_catch_up_backup_does_not_delay_the_next_daily_one(tmp_path):
    early = dataclasses.replace(SEASON, start=ny(2027, 1, 1, 0, 0))
    s = Setup(tmp_path, ny(2027, 1, 5, 16, 55), season=early)
    backup(s.db, s.season_file, early, ny(2027, 1, 3, 17, 0))
    s.tick_at(ny(2027, 1, 5, 16, 55))  # catches up 01-04 17:00
    s.tick_at(ny(2027, 1, 5, 17, 0))  # the 10-minute wait is for retries after a failure only
    assert s.made() == [ny(2027, 1, 3, 17, 0), ny(2027, 1, 5, 16, 55), ny(2027, 1, 5, 17, 0)]


class Failing:
    def __init__(self, backups):
        self.backups = backups
        self.calls = []
        self.fail = True

    def latest_at(self):
        return self.backups.latest_at()

    def take(self, now):
        self.calls.append(now)
        if self.fail:
            raise OSError("No space left on device")
        return self.backups.take(now)


def test_a_failing_backup_is_logged_and_retried_after_10_minutes(tmp_path, caplog):
    strategy = FakeStrategy(A)  # decides at 09:45 on trading days
    season = dataclasses.replace(SEASON, start=ny(2027, 1, 4, 9, 30))
    s = Setup(tmp_path, ny(2027, 1, 4, 17, 0), [strategy], season=season, valuer=True)
    failing = Failing(s.backups)
    s.worker.backups = failing
    with caplog.at_level(logging.INFO, logger="worker"):
        s.tick_at(ny(2027, 1, 4, 17, 0))
    assert len(failing.calls) == 1
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == ["backup failed"]
    assert "No space left on device" in caplog.text
    # The strategy and valuation jobs of that tick still ran.
    assert [r["status"] for r in s.runner.runs(A)] == ["missed"]
    assert s.worker.valuer.last_scheduled_at() == ny(2027, 1, 4, 16, 0).astimezone(UTC)
    for minutes in (1, 5, 9):
        s.tick_at(ny(2027, 1, 4, 17, minutes))
    assert len(failing.calls) == 1  # no sooner than 10 minutes later
    failing.fail = False
    with caplog.at_level(logging.INFO, logger="worker"):
        s.tick_at(ny(2027, 1, 4, 17, 10))
    assert len(failing.calls) == 2
    assert s.made() == [ny(2027, 1, 4, 17, 10)]
    assert f"backup {latest_backup(s.db, s.season_file)}" in caplog.text


def test_a_backup_job_in_flight_is_not_doubled(tmp_path):
    s = Setup(tmp_path, ny(2027, 1, 4, 17, 0))
    calls = []

    class Pending:
        def submit(self, fn, *args):
            calls.append(fn)
            return SimpleNamespace(done=lambda: False)

    s.worker.executor = Pending()
    s.tick_at(ny(2027, 1, 4, 17, 0))
    s.tick_at(ny(2027, 1, 4, 17, 30))
    assert len(calls) == 1


# ---- the heartbeat (AC 8) ----

class Ticks:
    """A worker whose tick sets `stop` after `n` ticks."""

    def __init__(self, stop, n, check=None):
        self.stop = stop
        self.n = n
        self.ticks = 0
        self.check = check

    def tick(self):
        self.ticks += 1
        if self.check:
            self.check()
        if self.ticks >= self.n:
            self.stop.set()


def test_the_loop_writes_the_heartbeat_before_each_tick(tmp_path, monkeypatch):
    path = heartbeat_path(tmp_path / "season.db")
    clock = FakeClock(datetime(2027, 1, 4, 15, 0, 7, 123456, tzinfo=UTC))
    seen = []
    replaced = []
    real_replace = os.replace

    def spy(src, dst):
        replaced.append((Path(src).parent, Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(worker.os, "replace", spy)
    stop = threading.Event()

    def check():
        seen.append(path.read_text())
        clock.now += timedelta(seconds=15)

    worker.run_loop(Ticks(stop, 2, check), stop, path, clock, wait=0)
    assert seen == [f"2027-01-04T15:00:07.123456+00:00 {os.getpid()}\n",
                    f"2027-01-04T15:00:22.123456+00:00 {os.getpid()}\n"]
    assert replaced == [(tmp_path, path), (tmp_path, path)]  # a temporary file in the same folder, moved
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]


def test_the_heartbeat_takes_the_clock_in_utc(tmp_path):
    path = tmp_path / "hb"
    worker.write_heartbeat(path, datetime(2027, 11, 7, 1, 30, tzinfo=NEW_YORK, fold=1))
    assert path.read_text() == f"2027-11-07T06:30:00+00:00 {os.getpid()}\n"


def test_a_failing_heartbeat_write_never_stops_the_worker(tmp_path, monkeypatch, caplog):
    def full(**kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(worker.tempfile, "mkstemp", full)
    stop = threading.Event()
    ticks = Ticks(stop, 3)
    with caplog.at_level(logging.ERROR, logger="worker"):
        worker.run_loop(ticks, stop, tmp_path / "hb", FakeClock(datetime(2027, 1, 4, tzinfo=UTC)), wait=0)
    assert ticks.ticks == 3
    assert [r.getMessage() for r in caplog.records] == [f"could not write the heartbeat {tmp_path / 'hb'}"] * 3
    assert list(tmp_path.iterdir()) == []


def test_a_write_cut_short_leaves_no_temporary_file(tmp_path, monkeypatch):
    def broken(src, dst):
        raise OSError("disk gone")

    monkeypatch.setattr(worker.os, "replace", broken)
    with pytest.raises(OSError):
        worker.write_heartbeat(tmp_path / "hb", datetime(2027, 1, 4, tzinfo=UTC))
    assert list(tmp_path.iterdir()) == []


def test_a_clean_stop_removes_the_heartbeat(tmp_path, monkeypatch, capsys):
    season_file = tmp_path / "season.toml"
    season_file.write_text((ROOT / "config" / "season.toml").read_text())
    db = tmp_path / "season.db"
    init_season(db, SEASON)
    handlers = {}
    monkeypatch.setattr(worker.signal, "signal", lambda signum, fn: handlers.__setitem__(signum, fn))
    monkeypatch.setattr(worker, "build_market_data", lambda clock, out=print: FreshQuotes(clock))
    monkeypatch.setattr(worker, "keep_awake", lambda out=print: None)
    written = []

    def one_tick(w, stop, heartbeat, clock, wait=worker.TICK_SECONDS):
        worker.write_heartbeat(heartbeat, clock())
        written.append(heartbeat.read_text())
        handlers[worker.signal.SIGTERM]()  # SIGTERM
        assert stop.is_set()

    monkeypatch.setattr(worker, "run_loop", one_tick)
    assert worker.main(["--db", str(db), "--season", str(season_file)]) == 0
    assert len(written) == 1 and written[0].endswith(f" {os.getpid()}\n")
    assert not heartbeat_path(db).exists()


# ---- SEASON=dev (AC 11) ----

@pytest.fixture
def paths(tmp_path, monkeypatch):
    """season_paths with dev, test and real pointing into tmp_path; SEASON=dev."""
    data = tmp_path / "data"
    data.mkdir()
    table = {"dev": (DEV_FILE, data / "dev.db"), "test": (data / "season-test.toml", data / "test.db"),
             "real": (ROOT / "config" / "season.toml", data / "season.db")}

    def fake(name):
        if name not in table:
            raise ValueError(name)
        return table[name]

    for module in (season_cmd, ops, worker):
        monkeypatch.setattr(module, "season_paths", fake)
    monkeypatch.setattr(config, "SEASON", "dev")
    return SimpleNamespace(data=data, db=table["dev"][1])


def test_dev_init_creates_the_dev_database_and_refuses_a_second_time(paths):
    out = []
    now = datetime(2026, 12, 1, 14, 0, tzinfo=UTC)
    assert season_cmd.main(["init"], out.append, lambda: now) == 0
    assert out == [f"initialised season dev: database {paths.db}, season file {DEV_FILE}, start 2026-11-30 09:30 ET"]
    assert sorted(p.name for p in paths.data.iterdir()) == ["dev.db"]
    led = load_season(DEV_FILE)
    assert [c.id for c in led.competitors] == ["example-spy"]
    out.clear()
    before = snapshot(paths.data)
    assert season_cmd.main(["init"], out.append, lambda: now) == 1
    assert out[0].startswith("error: season database already exists")
    assert snapshot(paths.data) == before


def test_dev_reset_refuses_and_changes_nothing(paths):
    season_cmd.main(["init"], lambda line: None, lambda: datetime(2026, 12, 1, tzinfo=UTC))
    before = snapshot(paths.data)
    out = []
    assert season_cmd.main(["reset"], out.append, lambda: datetime(2026, 12, 2, tzinfo=UTC)) == 1
    assert out == ["error: reset only works on the test season; the real season database is never reset"]
    assert snapshot(paths.data) == before


def test_dev_worker_ops_and_backup_use_the_dev_database(paths, tmp_path, monkeypatch, capsys):
    season_cmd.main(["init"], lambda line: None, lambda: datetime(2026, 12, 1, tzinfo=UTC))
    handlers = {}
    monkeypatch.setattr(worker.signal, "signal", lambda signum, fn: handlers.__setitem__(signum, fn))
    monkeypatch.setattr(worker, "build_market_data", lambda clock, out=print: FreshQuotes(clock))
    monkeypatch.setattr(worker, "keep_awake", lambda out=print: handlers[worker.signal.SIGTERM]())
    assert worker.main([]) == 0
    assert capsys.readouterr().out.splitlines()[:2] == [f"season dev, database {paths.db}", "example-spy implemented"]
    _code, out = run_ops(tmp_path, FakeSystem(), "status")
    assert out[0] == f"active season dev, database {paths.db}, start 2026-11-30 09:30 ET"
    out = []
    assert season_cmd.main(["backup"], out.append, lambda: datetime(2026, 12, 1, 22, tzinfo=UTC)) == 0
    assert out == [f"backup {paths.data / 'backups' / 'dev-20261201T220000Z.db'}"]


def test_dev_app_shows_the_dev_season(paths, monkeypatch):
    season_cmd.main(["init"], lambda line: None, lambda: datetime(2026, 12, 1, tzinfo=UTC))
    monkeypatch.setattr(routes, "season_paths", season_cmd.season_paths)
    client = create_app(lambda: datetime(2026, 12, 1, 15, tzinfo=UTC)).test_client()
    for url in ("/", "/status"):
        response = client.get(url)
        assert response.status_code == 200
        assert '<span class="label">Season</span> dev' in response.get_data(as_text=True)


# ---- the LaunchAgent (AC 12) ----

class LaunchSystem(FakeSystem):
    def __init__(self, reply=(0, "")):
        super().__init__()
        self.launchctl_calls = []
        self.reply = reply

    def uid(self):
        return 501

    def launchctl(self, args):
        self.launchctl_calls.append(args)
        return self.reply


def run_agent(root, home, system, *argv):
    out = []
    code = ops.main(list(argv), out.append, system, root, home)
    return code, out


def plist_of(home):
    return home / "Library" / "LaunchAgents" / "local.market2027.plist"


def test_install_writes_the_launch_agent(tmp_path):
    root, home = tmp_path / "clone", tmp_path / "home"
    root.mkdir()
    system = LaunchSystem()
    code, out = run_agent(root, home, system, "install")
    path = plist_of(home)
    assert code == 0
    assert out == [f"installed {path}: starts app and worker at each login"]
    with open(path, "rb") as f:
        agent = plistlib.load(f)
    assert agent == {
        "Label": "local.market2027",
        "ProgramArguments": [str(root / "venv" / "bin" / "python"), str(root / "scripts" / "ops.py"), "start"],
        "WorkingDirectory": str(root),
        "RunAtLoad": True,
        "AbandonProcessGroup": True,
        "StandardOutPath": str(root / "logs" / "launchd.log"),
        "StandardErrorPath": str(root / "logs" / "launchd.log"),
    }
    assert "KeepAlive" not in agent
    assert (root / "logs").is_dir()
    assert system.spawned == [] and system.signals == [] and system.launchctl_calls == []

    code, out = run_agent(root, home, system, "install", "--port", "5090")
    assert code == 0
    with open(path, "rb") as f:
        assert plistlib.load(f)["ProgramArguments"][-3:] == ["start", "--port", "5090"]


def test_install_from_another_clone_is_refused(tmp_path):
    root, other, home = tmp_path / "clone", tmp_path / "other", tmp_path / "home"
    run_agent(root, home, LaunchSystem(), "install")
    before = plist_of(home).read_bytes()
    system = LaunchSystem()
    code, out = run_agent(other, home, system, "install")
    assert code == 1
    assert out == [f"error: {plist_of(home)} starts another clone, {root}: uninstall it from there first"]
    assert plist_of(home).read_bytes() == before
    code, out = run_agent(other, home, system, "uninstall")
    assert code == 1 and plist_of(home).read_bytes() == before
    assert system.launchctl_calls == []


def test_uninstall_unloads_and_removes_it(tmp_path):
    root, home = tmp_path / "clone", tmp_path / "home"
    run_agent(root, home, LaunchSystem(), "install")
    system = LaunchSystem()
    code, out = run_agent(root, home, system, "uninstall")
    assert code == 0 and out == [f"uninstalled {plist_of(home)}"]
    assert system.launchctl_calls == [["bootout", "gui/501/local.market2027"]]
    assert not plist_of(home).exists()
    assert system.spawned == [] and system.signals == []


def test_uninstall_ignores_an_agent_that_is_not_loaded(tmp_path):
    root, home = tmp_path / "clone", tmp_path / "home"
    for reply in ((3, "Boot-out failed: 3: No such process\n"),
                  (113, 'Could not find service "local.market2027" in domain for user gui: 501\n')):
        run_agent(root, home, LaunchSystem(), "install")
        code, _out = run_agent(root, home, LaunchSystem(reply), "uninstall")
        assert code == 0 and not plist_of(home).exists()


def test_uninstall_keeps_the_plist_when_launchctl_fails_otherwise(tmp_path):
    root, home = tmp_path / "clone", tmp_path / "home"
    run_agent(root, home, LaunchSystem(), "install")
    code, out = run_agent(root, home, LaunchSystem((5, "Boot-out failed: 5: Input/output error\n")), "uninstall")
    assert code == 1 and out == ["error: launchctl bootout failed (5): Boot-out failed: 5: Input/output error"]
    assert plist_of(home).exists()


def test_uninstall_with_no_plist(tmp_path):
    system = LaunchSystem()
    code, out = run_agent(tmp_path, tmp_path / "home", system, "uninstall")
    assert code == 0 and out == ["not installed"]
    assert system.launchctl_calls == []


def test_an_unreadable_plist_is_refused(tmp_path):
    root, home = tmp_path / "clone", tmp_path / "home"
    plist_of(home).parent.mkdir(parents=True)
    plist_of(home).write_bytes(b"not a plist")
    code, out = run_agent(root, home, LaunchSystem(), "install")
    assert code == 1 and out[0].startswith(f"error: cannot read {plist_of(home)}: ")
    assert plist_of(home).read_bytes() == b"not a plist"


def test_install_and_uninstall_bad_arguments_exit_2(tmp_path):
    for argv in (["install", "worker"], ["uninstall", "app"], ["uninstall", "--port", "5090"]):
        with pytest.raises(SystemExit) as exc:
            ops.main(argv, lambda line: None, LaunchSystem(), tmp_path, tmp_path / "home")
        assert exc.value.code == 2


def test_ops_start_keeps_the_default_port(tmp_path, monkeypatch):
    test_file, db = tmp_path / "season-test.toml", tmp_path / "test.db"
    monkeypatch.setattr(ops, "season_paths", lambda name: (test_file, db))
    system = LaunchSystem()
    run_agent(tmp_path, tmp_path / "home", system, "start", "app")
    assert system.spawned[0][0][-2:] == ["--port", "5080"]


def test_the_real_system_runs_launchctl_bootout_only():
    text = (ROOT / "scripts" / "ops.py").read_text()
    assert text.count('self.system.launchctl(') == 1
    assert '["bootout", f"gui/{self.system.uid()}/{LABEL}"]' in text
    assert "SIGKILL" not in text.replace("never SIGKILL", "")
