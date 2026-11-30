"""Backups of a season database with its season file, and restoring one.

A backup is `<db folder>/backups/<season name>-<UTC %Y%m%dT%H%M%SZ>.db`, copied
with the SQLite online backup API (so a running worker and the WAL are
handled), with a byte copy of the season file beside it as `.toml`. A backup
belongs to a season when its `.toml` is byte-identical to the season file, so
an earlier test season with the same name is never taken for the current one.
Only the season database and the season file are backed up. See docs/RUNBOOK.md
"Backups".
"""
import os
import re
import sqlite3
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from engine.ledger import BUSY_TIMEOUT_MS, SCHEMA_VERSION
from engine.season import (
    SeasonRefused,
    _same_file,
    _utc_now,
    _worker_running,
    load_season,
    worker_lock,
    worker_lock_holder,
)
from marketdata.calendar import NEW_YORK

FOLDER = "backups"
KEEP = 30  # newest backups kept per season
STAMP = "%Y%m%dT%H%M%SZ"
NAME = re.compile(r"(?P<name>.+)-(?P<stamp>\d{8}T\d{6}Z)\.db")
PARTIAL = ".partial"
BACKUP_AT = time(17, 0)  # New York: the worker's daily backup, after the 16:00 snapshot
BUSY_SECONDS = BUSY_TIMEOUT_MS / 1000  # how long to wait for another process's write, as the ledger does


def backup_folder(db_path):
    return Path(db_path).parent / FOLDER


def backup_time(path):
    """The UTC time in a backup's file name."""
    return datetime.strptime(NAME.fullmatch(Path(path).name)["stamp"], STAMP).replace(tzinfo=UTC)


def daily_time(now):
    """The most recent 17:00 New York at or before `now`, in UTC."""
    now = _utc_now(now)
    day = now.astimezone(NEW_YORK).date()
    at = datetime.combine(day, BACKUP_AT, tzinfo=NEW_YORK).astimezone(UTC)
    if at > now:
        at = datetime.combine(day - timedelta(days=1), BACKUP_AT, tzinfo=NEW_YORK).astimezone(UTC)
    return at


def _open(db_path):
    """A read-write connection to an existing file that waits for writers like the ledger."""
    uri = Path(db_path).resolve().as_uri() + "?mode=rw"
    return sqlite3.connect(uri, uri=True, timeout=BUSY_SECONDS, isolation_level=None)


def _open_frozen(path):
    """A read-only connection that takes no lock and makes no side file (the file must not change)."""
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def _copy(source, target):
    """Copy the database `source` (a connection) into the new file `target` with the backup API."""
    dest = sqlite3.connect(target)
    try:
        source.backup(dest)
    finally:
        dest.close()


def _integrity(path):
    """PRAGMA integrity_check of a closed database file: ["ok"] when it is sound."""
    conn = _open_frozen(path)
    try:
        return [row[0] for row in conn.execute("PRAGMA integrity_check")]
    finally:
        conn.close()


def _mine(folder, name, text):
    """Backups of season `name` whose .toml is byte-identical to `text`, oldest first."""
    found = []
    for path in folder.glob("*.db"):
        match = NAME.fullmatch(path.name)
        if match and match["name"] == name and _toml_is(path, text):
            found.append((match["stamp"], path))
    return [path for _stamp, path in sorted(found)]


def _toml_is(path, text):
    try:
        return path.with_suffix(".toml").read_bytes() == text
    except FileNotFoundError:
        return False


def backup(db_path, season_file, season, now):
    """Back up the season database and its season file; returns the backup's path.

    Raises SeasonRefused, leaving no new `.db` file, for a missing database, a
    taken name or a copy that fails PRAGMA integrity_check. Then keeps the KEEP
    newest backups of this season and deletes older ones.
    """
    db_path, season_file = Path(db_path), Path(season_file)
    now = _utc_now(now)
    if not db_path.is_file():
        raise SeasonRefused(f"no database at {db_path}")
    text = season_file.read_bytes()
    folder = backup_folder(db_path)
    stem = f"{season.name}-{now:{STAMP}}"
    final, toml = folder / f"{stem}.db", folder / f"{stem}.toml"
    partial = folder / f"{stem}.db{PARTIAL}"
    folder.mkdir(exist_ok=True)
    for old in folder.glob(f"*.db{PARTIAL}"):  # left by a backup cut short
        match = NAME.fullmatch(old.name[:-len(PARTIAL)])
        if match and match["name"] == season.name:
            old.unlink()
    for path in (final, toml):
        if os.path.lexists(path):
            raise SeasonRefused(f"backup file {path} already exists: try again in a second")
    guard = _open(db_path)
    try:
        # While the guard holds the write lock no write can land, so the copy is the
        # database as of one moment; a writer holding it longer than BUSY_SECONDS fails the backup.
        guard.execute("BEGIN IMMEDIATE")
        source = _open(db_path)
        try:
            _copy(source, partial)
        finally:
            source.close()
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    finally:
        guard.close()
    try:
        check = _integrity(partial)
        if check != ["ok"]:
            raise SeasonRefused(f"the copy of {db_path} fails the integrity check: {check[0]}")
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    os.replace(partial, final)
    toml.write_bytes(text)
    for old in _mine(folder, season.name, text)[:-KEEP]:
        old.unlink()
        old.with_suffix(".toml").unlink(missing_ok=True)
    return final


def latest_backup(db_path, season_file):
    """The newest backup of the season in `season_file` (its .toml byte-identical), or None."""
    folder = backup_folder(db_path)
    if not folder.is_dir():
        return None
    text = Path(season_file).read_bytes()
    found = []
    for path in folder.glob("*.db"):
        match = NAME.fullmatch(path.name)
        if match and _toml_is(path, text):
            found.append((match["stamp"], path))
    return max(found)[1] if found else None


def restore(backup_path, db_path, season_file, now):
    """Make `db_path` a copy of a backup; returns the archive path of the replaced database, or None.

    Refuses, with nothing moved, created or changed, while a worker holds the
    database's worker lock, for a missing or damaged backup, another schema
    version, other competitors, a missing or different `.toml`, or a taken
    archive name. Otherwise, holding the worker lock, it moves the current
    database and its -wal/-shm files to `<db folder>/archive/<season name>-replaced-<UTC>.db`
    and puts the copy in its place. The replaced database is never deleted.
    """
    backup_path, db_path, season_file = Path(backup_path), Path(db_path), Path(season_file)
    now = _utc_now(now)
    season = load_season(season_file)
    held, pid = worker_lock_holder(db_path)
    if held:
        raise SeasonRefused(_worker_running(db_path, pid))
    _check_restore(backup_path, db_path, season_file, season, now)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock = worker_lock(db_path)
    if lock is None:
        raise SeasonRefused(_worker_running(db_path, worker_lock_holder(db_path)[1]))
    try:
        archive = _check_restore(backup_path, db_path, season_file, season, now)
        if db_path.exists():
            _check_not_in_use(db_path)
        partial = Path(f"{db_path}.restore{PARTIAL}")
        partial.unlink(missing_ok=True)  # left by a restore cut short
        try:
            source = _open_frozen(backup_path)
            try:
                _copy(source, partial)
            finally:
                source.close()
            moved = [suffix for suffix in ("", "-wal", "-shm") if os.path.lexists(f"{db_path}{suffix}")]
            if moved:
                # A -wal left without its database would be replayed onto the copy: it moves too.
                archive.parent.mkdir(parents=True, exist_ok=True)
                for suffix in moved:
                    os.rename(f"{db_path}{suffix}", f"{archive}{suffix}")
            os.replace(partial, db_path)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
    finally:
        os.close(lock)
    return archive if moved else None


def _check_restore(backup_path, db_path, season_file, season, now):
    """The archive path, after the checks that change nothing. Raises SeasonRefused."""
    if not backup_path.is_file():
        raise SeasonRefused(f"no backup at {backup_path}")
    if _same_file(backup_path, db_path):
        raise SeasonRefused(f"{backup_path} is the season database itself")
    toml = backup_path.with_suffix(".toml")
    if not toml.is_file():
        raise SeasonRefused(f"backup {backup_path} has no season file {toml}")
    if toml.read_bytes() != season_file.read_bytes():
        raise SeasonRefused(f"backup {backup_path} is of another season: {toml} differs from {season_file}")
    try:
        conn = _open_frozen(backup_path)
        try:
            check = [row[0] for row in conn.execute("PRAGMA integrity_check")]
            if check != ["ok"]:
                raise SeasonRefused(f"backup {backup_path} fails the integrity check: {check[0]}")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != SCHEMA_VERSION:
                raise SeasonRefused(f"backup {backup_path} has database schema version {version},"
                                    f" this code expects {SCHEMA_VERSION}")
            ids = {row[0] for row in conn.execute("SELECT id FROM competitors")}
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise SeasonRefused(f"backup {backup_path} cannot be read: {exc}") from None
    if ids != {c.id for c in season.competitors}:
        raise SeasonRefused(f"backup {backup_path} does not hold the competitors of {season_file}")
    archive = db_path.parent / "archive" / f"{season.name}-replaced-{now:{STAMP}}.db"
    for path in (archive, Path(f"{archive}-wal"), Path(f"{archive}-shm")):
        if os.path.lexists(path):
            raise SeasonRefused(f"archive file {path} already exists: try again in a second")
    return archive


def _check_not_in_use(db_path):
    """Raises sqlite3.OperationalError when another process holds the database's write lock.

    The database and its -wal are left as they are: closing this connection never
    checkpoints, so the replaced database is archived exactly as it was found.
    """
    conn = _open(db_path)
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        raise  # locked (or cannot be opened): nothing is moved
    except sqlite3.DatabaseError:
        pass  # damaged: that is what the restore replaces
    finally:
        conn.close()


class Backups:
    """The worker's view of one season's backups."""

    def __init__(self, db_path, season_file, season):
        self.db_path = db_path
        self.season_file = season_file
        self.season = season

    def latest_at(self):
        """The UTC time of the newest backup of this season, or None."""
        path = latest_backup(self.db_path, self.season_file)
        return None if path is None else backup_time(path)

    def take(self, now):
        return backup(self.db_path, self.season_file, self.season, now)
