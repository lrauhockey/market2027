"""engine/backup.py and `season.py backup|restore`: WAL contents, crashes, retention, refusals, restore."""
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app import create_app
from engine import backup as backup_module
from engine import metrics
from engine.backup import backup, backup_time, latest_backup, restore
from engine.ledger import Ledger, OrderRequest, connect
from engine.season import SeasonRefused, init_season, load_season, worker_lock
from marketdata.base import Quote
from marketdata.calendar import MarketCalendar
from scripts import season as season_cmd
from scripts.seed_sample import seed
from tests.runner_fakes import ROOT, SEASON

NOW = datetime(2027, 1, 5, 22, 0, 1, tzinfo=UTC)  # 17:00:01 New York
SEED_NOW = datetime(2026, 11, 28, 17, 0, tzinfo=UTC)


@pytest.fixture
def s(tmp_path):
    """A fresh season database in tmp_path/data with a copy of config/season.toml."""
    data = tmp_path / "data"
    data.mkdir()
    season_file = tmp_path / "season.toml"
    season_file.write_text((ROOT / "config" / "season.toml").read_text())
    db = data / "season.db"
    init_season(db, SEASON)
    return type("S", (), {"data": data, "file": season_file, "db": db, "backups": data / "backups",
                          "season": load_season(season_file)})


def files(folder):
    """{relative path: bytes} of every file under folder."""
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def names(folder):
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def frozen(path, sql):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def cash_a(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT cash_cents FROM cash WHERE competitor_id = 'ai-claude-stocks'").fetchone()[0]
    finally:
        conn.close()


# ---- backup (AC 6) ----

def test_backup_copies_the_database_and_season_file(s):
    path = backup(s.db, s.file, s.season, NOW)
    assert path == s.backups / "2027-20270105T220001Z.db"
    assert backup_time(path) == NOW.replace(microsecond=0)
    assert path.with_suffix(".toml").read_bytes() == s.file.read_bytes()
    assert frozen(path, "PRAGMA integrity_check") == [("ok",)]
    assert names(s.backups) == ["2027-20270105T220001Z.db", "2027-20270105T220001Z.toml"]
    assert latest_backup(s.db, s.file) == path


def test_backup_holds_rows_only_in_the_wal(s):
    conn = connect(s.db)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute("UPDATE cash SET cash_cents = 1234 WHERE competitor_id = 'ai-claude-stocks'")
    try:
        assert Path(f"{s.db}-wal").stat().st_size > 0
        main_only = frozen(s.db, "SELECT cash_cents FROM cash WHERE competitor_id = 'ai-claude-stocks'")
        assert main_only == [(10000000,)]  # the change is in the -wal only
        path = backup(s.db, s.file, s.season, NOW)
    finally:
        conn.close()
    assert frozen(path, "SELECT cash_cents FROM cash WHERE competitor_id = 'ai-claude-stocks'") == [(1234,)]


def test_a_crash_before_the_replace_leaves_only_a_partial(s, monkeypatch):
    def crash(src, dst):
        raise KeyboardInterrupt("power cut")

    monkeypatch.setattr(backup_module.os, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        backup(s.db, s.file, s.season, NOW)
    assert names(s.backups) == ["2027-20270105T220001Z.db.partial"]
    assert latest_backup(s.db, s.file) is None
    monkeypatch.undo()
    later = NOW + timedelta(days=1)
    path = backup(s.db, s.file, s.season, later)
    assert names(s.backups) == [path.name, path.with_suffix(".toml").name]


def test_a_partial_of_another_season_is_left_alone(s):
    s.backups.mkdir()
    (s.backups / "test-20270101T000000Z.db.partial").write_bytes(b"other")
    backup(s.db, s.file, s.season, NOW)
    assert "test-20270101T000000Z.db.partial" in names(s.backups)


def test_backup_refuses_a_missing_database(s, tmp_path):
    with pytest.raises(SeasonRefused, match="no database at"):
        backup(tmp_path / "none.db", s.file, s.season, NOW)
    assert not (tmp_path / "backups").exists()


def test_backup_refuses_a_taken_name(s):
    first = backup(s.db, s.file, s.season, NOW)
    before = files(s.backups)
    with pytest.raises(SeasonRefused, match="already exists"):
        backup(s.db, s.file, s.season, NOW)
    assert files(s.backups) == before and first.exists()


def test_backup_refuses_a_copy_failing_the_integrity_check(s, monkeypatch):
    monkeypatch.setattr(backup_module, "_integrity", lambda path: ["*** in database main *** Page 3 is never used"])
    with pytest.raises(SeasonRefused, match="fails the integrity check: \\*\\*\\* in database main"):
        backup(s.db, s.file, s.season, NOW)
    assert names(s.backups) == []


def test_retention_keeps_30_and_never_touches_other_seasons(s):
    s.backups.mkdir()
    other = s.backups / "dev-20260101T000000Z.db"  # another season
    other.write_bytes(b"dev")
    other.with_suffix(".toml").write_bytes(b"dev season")
    earlier = s.backups / "2027-20260101T000000Z.db"  # the same name, another season file
    earlier.write_bytes(b"earlier")
    earlier.with_suffix(".toml").write_bytes(s.file.read_bytes().replace(b"2027-01-04T09:30", b"2026-12-01T09:00"))
    made = [backup(s.db, s.file, s.season, NOW + timedelta(seconds=i)) for i in range(32)]
    kept = [p for p in sorted(s.backups.glob("2027-2027*.db"))]
    assert kept == made[2:]
    for gone in made[:2]:
        assert not gone.exists() and not gone.with_suffix(".toml").exists()
    for path in (other, earlier):
        assert path.exists() and path.with_suffix(".toml").exists()
    assert latest_backup(s.db, s.file) == made[-1]


def test_latest_backup_ignores_a_backup_with_another_toml(s):
    assert latest_backup(s.db, s.file) is None
    mine = backup(s.db, s.file, s.season, NOW)
    newer = s.backups / "2027-20270201T000000Z.db"
    newer.write_bytes(mine.read_bytes())
    newer.with_suffix(".toml").write_bytes(s.file.read_bytes() + b"# another test season\n")
    no_toml = s.backups / "2027-20270301T000000Z.db"
    no_toml.write_bytes(mine.read_bytes())
    assert latest_backup(s.db, s.file) == mine


# ---- restore (AC 3 and 5) ----

def test_restore_into_a_new_path(s, tmp_path):
    path = backup(s.db, s.file, s.season, NOW)
    target = tmp_path / "drill" / "drill.db"
    assert restore(path, target, s.file, NOW + timedelta(minutes=1)) is None
    assert frozen(target, "SELECT COUNT(*) FROM competitors") == [(10,)]
    assert names(target.parent) == ["drill.db", "drill.db.worker.lock"]


def leave_side_files(db):
    """-wal and -shm files as a process killed with the database open leaves them."""
    conn = connect(db)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute("UPDATE cash SET cash_cents = 777 WHERE competitor_id = 'ai-claude-stocks'")
    wal, shm = Path(f"{db}-wal").read_bytes(), Path(f"{db}-shm").read_bytes()
    conn.close()
    Path(f"{db}-wal").write_bytes(wal)
    Path(f"{db}-shm").write_bytes(shm)


def test_restore_over_the_live_database_archives_it(s):
    path = backup(s.db, s.file, s.season, NOW)
    leave_side_files(s.db)
    later = NOW + timedelta(hours=1)
    archive = restore(path, s.db, s.file, later)
    assert archive == s.data / "archive" / "2027-replaced-20270105T230001Z.db"
    assert names(archive.parent) == [archive.name, f"{archive.name}-shm", f"{archive.name}-wal"]
    assert cash_a(archive) == 777  # the replaced database is kept, its -wal included
    assert cash_a(s.db) == 10000000
    for suffix in ("-wal", "-shm"):
        assert not os.path.exists(f"{s.db}{suffix}")
    assert not Path(f"{s.db}.restore.partial").exists()


def test_restore_moves_the_side_files_of_a_damaged_database(s):
    path = backup(s.db, s.file, s.season, NOW)
    leave_side_files(s.db)
    s.db.write_bytes(b"not a database" * 1000)
    archive = restore(path, s.db, s.file, NOW + timedelta(hours=1))
    assert names(archive.parent) == [archive.name, f"{archive.name}-shm", f"{archive.name}-wal"]
    assert cash_a(s.db) == 10000000
    for suffix in ("-wal", "-shm"):
        assert not os.path.exists(f"{s.db}{suffix}")


def test_restore_moves_side_files_left_without_a_database(s):
    path = backup(s.db, s.file, s.season, NOW)
    leave_side_files(s.db)
    s.db.unlink()
    archive = restore(path, s.db, s.file, NOW + timedelta(hours=1))
    assert names(archive.parent) == [f"{archive.name}-shm", f"{archive.name}-wal"]
    assert cash_a(s.db) == 10000000


def test_restore_replaces_a_damaged_database(s):
    path = backup(s.db, s.file, s.season, NOW)
    s.db.write_bytes(b"not a database" * 1000)
    archive = restore(path, s.db, s.file, NOW + timedelta(hours=1))
    assert archive.read_bytes() == b"not a database" * 1000
    assert cash_a(s.db) == 10000000


def refused_cases():
    """(name, setup(s, backup path) -> None, message) of every refusal."""
    def corrupt(s, path):
        data = bytearray(path.read_bytes())
        data[100:] = b"\x55" * (len(data) - 100)
        path.write_bytes(bytes(data))

    def version(s, path):
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA user_version = 99")
        conn.close()

    def earlier_season(s, path):
        toml = path.with_suffix(".toml")
        toml.write_bytes(toml.read_bytes().replace(b"start = 2027-01-04T09:30:00", b"start = 2026-12-01T09:07:00"))

    def taken(s, path):
        (s.data / "archive").mkdir()
        (s.data / "archive" / "2027-replaced-20270105T230001Z.db-wal").write_bytes(b"taken")

    return [
        ("corrupt", corrupt, "cannot be read: |fails the integrity check"),
        ("version", version, "has database schema version 99, this code expects 1"),
        ("toml differs", earlier_season, "is of another season"),
        ("toml missing", lambda s, path: path.with_suffix(".toml").unlink(), "has no season file"),
        ("archive taken", taken, "archive file .* already exists"),
    ]


@pytest.mark.parametrize("name, setup, message", refused_cases(), ids=[c[0] for c in refused_cases()])
def test_restore_refusals_change_nothing(s, name, setup, message):
    path = backup(s.db, s.file, s.season, NOW)
    leave_side_files(s.db)
    setup(s, path)
    before = files(s.data)
    later = NOW + timedelta(hours=1)
    with pytest.raises(SeasonRefused, match=message):
        restore(path, s.db, s.file, later)
    assert files(s.data) == before
    out = []
    argv = ["restore", str(path), "--db", str(s.db), "--season", str(s.file)]
    assert season_cmd.main(argv, out.append, lambda: later) == 1
    assert len(out) == 1 and out[0].startswith("error: ")
    assert files(s.data) == before


def test_restore_refuses_while_a_worker_holds_the_lock(s):
    path = backup(s.db, s.file, s.season, NOW)
    fd = worker_lock(s.db)
    try:
        before = files(s.data)
        with pytest.raises(SeasonRefused, match=f"a worker is running on .* \\(pid {os.getpid()}\\)"):
            restore(path, s.db, s.file, NOW + timedelta(hours=1))
        out = []
        argv = ["restore", str(path), "--db", str(s.db), "--season", str(s.file)]
        assert season_cmd.main(argv, out.append, lambda: NOW + timedelta(hours=1)) == 1
        assert len(out) == 1 and out[0].startswith("error: a worker is running on")
        assert files(s.data) == before
    finally:
        os.close(fd)


def test_restore_refuses_a_missing_backup(s, tmp_path):
    with pytest.raises(SeasonRefused, match="no backup at"):
        restore(tmp_path / "none.db", s.db, s.file, NOW)


def test_restore_holds_the_worker_lock(s, monkeypatch):
    path = backup(s.db, s.file, s.season, NOW)
    seen = []
    real_copy = backup_module._copy

    def spy(source, target):
        seen.append(backup_module.worker_lock_holder(s.db))
        real_copy(source, target)

    monkeypatch.setattr(backup_module, "_copy", spy)
    restore(path, s.db, s.file, NOW + timedelta(hours=1))
    assert seen == [(True, os.getpid())]
    assert backup_module.worker_lock_holder(s.db) == (False, None)


@pytest.fixture
def locked(s, monkeypatch):
    """Another connection holds BEGIN IMMEDIATE on the database for the whole test."""
    monkeypatch.setattr(backup_module, "BUSY_SECONDS", 0.1)
    conn = connect(s.db)
    conn.execute("BEGIN IMMEDIATE")
    yield conn
    conn.execute("ROLLBACK")
    conn.close()


def test_backup_command_with_a_locked_database(s, locked):
    out = []
    assert season_cmd.main(["backup", "--db", str(s.db), "--season", str(s.file)], out.append, lambda: NOW) == 1
    assert out == ["error: database is locked"]
    assert names(s.backups) == []


def test_restore_command_with_a_locked_database(s, locked):
    s.backups.mkdir()
    copy = s.backups / "2027-20270101T000000Z.db"
    init_season(copy, SEASON)
    copy.with_suffix(".toml").write_bytes(s.file.read_bytes())
    before = files(s.data)
    out = []
    argv = ["restore", str(copy), "--db", str(s.db), "--season", str(s.file)]
    assert season_cmd.main(argv, out.append, lambda: NOW) == 1
    assert out == ["error: database is locked"]
    unchanged = ("-wal", "-shm", ".worker.lock")  # the lock file is made when the lock is taken
    assert {k: v for k, v in files(s.data).items() if not k.endswith(unchanged)} == {
        k: v for k, v in before.items() if not k.endswith(unchanged)}
    assert not (s.data / "archive").exists()


def test_backup_command(s, monkeypatch):
    out = []
    assert season_cmd.main(["backup", "--db", str(s.db), "--season", str(s.file)], out.append, lambda: NOW) == 0
    assert out == [f"backup {s.backups / '2027-20270105T220001Z.db'}"]
    out.clear()
    assert season_cmd.main(["backup", "--db", str(s.data / "none.db"), "--season", str(s.file)], out.append,
                           lambda: NOW) == 2
    assert out == [f"error: no database at {s.data / 'none.db'}"]
    out.clear()
    argv = ["restore", str(s.backups / "2027-20270105T220001Z.db"), "--db", str(s.db), "--season", str(s.file)]
    assert season_cmd.main(argv, out.append, lambda: NOW + timedelta(hours=1)) == 0
    archive = s.data / "archive" / "2027-replaced-20270105T230001Z.db"
    assert out == [f"archived {s.db} to {archive}", f"restored {s.backups / '2027-20270105T220001Z.db'} to {s.db}"]
    for argv in (["backup", "--season", "x.toml"], ["restore"], ["restore", "x.db", "--season", "x.toml"]):
        with pytest.raises(SystemExit) as exc:
            season_cmd.main(argv, out.append)
        assert exc.value.code == 2


def test_backup_command_mismatched_season_file_exits_2(s, tmp_path):
    out = []
    assert season_cmd.main(["backup", "--db", str(s.db), "--season", str(tmp_path / "none.toml")], out.append,
                           lambda: NOW) == 2
    assert len(out) == 1 and out[0].startswith("error: ")


# ---- a restore reproduces the leaderboard (AC 3) ----

def pages(db, season_file, season):
    client = create_app(lambda: SEED_NOW, db_path=db, season_file=season_file).test_client()
    result = {}
    for url in ["/"] + [f"/competitor/{c.id}" for c in season.competitors]:
        response = client.get(url)
        assert response.status_code == 200
        result[url] = response.get_data()
    return result


def one_more_fill(db, season):
    led = Ledger(db, season, MarketCalendar(), lambda: SEED_NOW)
    try:
        quote = Quote("BTC/USD", "crypto", Decimal("500.00"), None, None, SEED_NOW, "fake")
        order = OrderRequest("ai-claude-crypto", "extra:1", "BTC/USD", "crypto", "buy", quantity=1)
        result = led.submit(order, quote)
        assert result.status == "filled"
    finally:
        led.close()


def test_restore_reproduces_the_leaderboard(tmp_path):
    season_file, db = seed(tmp_path / "sample", SEED_NOW)
    season = load_season(season_file)
    board = metrics.leaderboard(db, season)
    shown = pages(db, season_file, season)
    path = backup(db, season_file, season, SEED_NOW)

    fresh = tmp_path / "drill" / "drill.db"
    assert restore(path, fresh, season_file, SEED_NOW) is None
    assert metrics.leaderboard(fresh, season) == board
    assert pages(fresh, season_file, season) == shown

    one_more_fill(db, season)
    assert pages(db, season_file, season)["/competitor/ai-claude-crypto"] != shown["/competitor/ai-claude-crypto"]
    leave_side_files(db)
    wal = Path(f"{db}-wal").read_bytes()
    archive = restore(path, db, season_file, SEED_NOW + timedelta(minutes=5))
    assert archive == db.parent / "archive" / "sample-replaced-20261128T170500Z.db"
    assert sorted(p.name for p in archive.parent.iterdir()) == [archive.name, f"{archive.name}-shm",
                                                                f"{archive.name}-wal"]
    assert Path(f"{archive}-wal").read_bytes() == wal
    assert Ledger(archive, season, MarketCalendar(), lambda: SEED_NOW).fills("ai-claude-crypto")[-1]["symbol"] == (
        "BTC/USD")
    assert metrics.leaderboard(db, season) == board
    assert pages(db, season_file, season) == shown


def test_a_backup_runs_while_another_thread_writes(s):
    """The guard waits for a writer like the ledger does, so a running worker never fails a backup."""
    conn = sqlite3.connect(s.db, isolation_level=None, check_same_thread=False)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE cash SET cash_cents = 5 WHERE competitor_id = 'ai-claude-stocks'")
    timer = threading.Timer(0.3, lambda: conn.execute("COMMIT"))
    timer.start()
    try:
        path = backup(s.db, s.file, s.season, NOW)
    finally:
        timer.join()
        conn.close()
    assert frozen(path, "SELECT cash_cents FROM cash WHERE competitor_id = 'ai-claude-stocks'") == [(5,)]
