"""Season settings, the active season's files, and creating or resetting a season database.

The real season is config/season.toml with data/season.db. The test season (the
dry run) is data/season-test.toml, written when it is initialised, with data/test.db.
The dev season is config/season-dev.toml with data/dev.db.
"""
import dataclasses
import fcntl
import os
import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from engine import ledger

ROOT = Path(__file__).resolve().parent.parent
MARKETS = ("stocks", "crypto", "options")
SEASON_PATHS = {
    "real": ("config/season.toml", "data/season.db"),
    "test": ("data/season-test.toml", "data/test.db"),
    "dev": ("config/season-dev.toml", "data/dev.db"),
}
BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


class SeasonRefused(Exception):
    """An init or reset that was refused before anything was created, moved or changed."""


@dataclass(frozen=True)
class Competitor:
    id: str
    name: str
    market: str
    source: str


@dataclass(frozen=True)
class Season:
    name: str
    timezone: str
    start: datetime
    end: datetime
    starting_cash: Decimal
    slippage_bps: dict
    stale_quote_seconds: dict
    competitors: tuple


def load_season(path):
    with open(path, "rb") as f:
        data = tomllib.load(f)
    tz = ZoneInfo(data["timezone"])
    if not isinstance(data["starting_cash"], str):
        # ValueError, as for any other bad setting in the file.
        raise ValueError("starting_cash must be a string, for example \"100000.00\"")  # noqa: TRY004
    competitors = []
    seen = set()
    for c in data["competitors"]:
        if c["id"] in seen:
            raise ValueError(f"competitor id {c['id']!r} repeats")
        if c["market"] not in MARKETS:
            raise ValueError(f"competitor {c['id']!r} has unknown market {c['market']!r}")
        seen.add(c["id"])
        competitors.append(Competitor(c["id"], c["name"], c["market"], c["source"]))
    stale = dict(data["stale_quote_seconds"])
    if "option" not in stale and any(c.market == "options" for c in competitors):
        raise ValueError("stale_quote_seconds has no option entry, needed by the options competitor:"
                         " add option = <seconds> under [stale_quote_seconds]")
    return Season(
        name=data["name"],
        timezone=data["timezone"],
        start=data["start"].replace(tzinfo=tz),
        end=data["end"].replace(tzinfo=tz),
        starting_cash=Decimal(data["starting_cash"]),
        slippage_bps=dict(data["slippage_bps"]),
        stale_quote_seconds=stale,
        competitors=tuple(competitors),
    )


def init_season(db_path, season):
    """Create a new season database. Refuses to touch an existing file."""
    db_path = Path(db_path)
    if db_path.exists():
        raise FileExistsError(f"season database already exists: {db_path}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive create, so a file appearing after the check above is never opened.
    os.close(os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    conn = ledger.connect(db_path)
    try:
        ledger.create_schema(conn)
        ledger.add_competitors(conn, season.competitors, season.starting_cash)
    finally:
        conn.close()


def season_paths(name):
    """(season file, database) of the season named by SEASON, as absolute paths."""
    if name not in SEASON_PATHS:
        raise ValueError(f"unknown season {name!r}: use dev, test or real")
    season_file, db_path = SEASON_PATHS[name]
    return ROOT / season_file, ROOT / db_path


def _string(text):
    out = []
    for ch in text:
        if ch in '"\\':
            out.append("\\" + ch)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _key(key):
    return key if BARE_KEY.fullmatch(key) else _string(key)


def _value(value):
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return repr(value)
    raise TypeError(f"cannot write {type(value).__name__} to a season file")


def _local(at, tz):
    return at.astimezone(tz).replace(tzinfo=None).isoformat()


def season_toml(season):
    """The season as the text of a season file; load_season of it gives an equal Season."""
    tz = ZoneInfo(season.timezone)
    lines = [
        "# Generated season file. Dates are local times in `timezone`.",
        f"name = {_string(season.name)}",
        f"timezone = {_string(season.timezone)}",
        f"start = {_local(season.start, tz)}",
        f"end = {_local(season.end, tz)}",
        f"starting_cash = {_string(str(season.starting_cash))}",
    ]
    for table in ("slippage_bps", "stale_quote_seconds"):
        lines += ["", f"[{table}]"]
        lines += [f"{_key(k)} = {_value(v)}" for k, v in getattr(season, table).items()]
    for c in season.competitors:
        lines += ["", "[[competitors]]"]
        lines += [f"{name} = {_string(getattr(c, name))}" for name in ("id", "name", "market", "source")]
    return "\n".join(lines) + "\n"


def _utc_now(now):
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    return now.astimezone(UTC)


def init_test_season(season_file, db_path, real_file, now):
    """Write the test season file from the real season and create the test database.

    The test season starts at `now` floored to the minute and ends at the real season's start.
    """
    season_file, db_path = Path(season_file), Path(db_path)
    now = _utc_now(now)
    real = load_season(real_file)
    if db_path.exists() or season_file.exists():
        raise SeasonRefused(f"season test is already initialised ({db_path}): use reset")
    # UTC: New York datetimes compare by wall time around the fall back.
    if now >= real.start.astimezone(UTC):
        raise SeasonRefused(f"the real season starts {real.start:%Y-%m-%d %H:%M} ET: no test season from then on")
    start = now.astimezone(ZoneInfo(real.timezone)).replace(second=0, microsecond=0)
    season = dataclasses.replace(real, name="test", start=start, end=real.start)
    text = season_toml(season)
    season_file.parent.mkdir(parents=True, exist_ok=True)
    with open(season_file, "x", encoding="utf-8") as f:
        f.write(text)
    try:
        init_season(db_path, season)
    except BaseException:
        season_file.unlink()
        raise
    return season


def init_real_season(db_path, real_file):
    """Create the real (or dev) season database from its season file. Refuses an existing file."""
    season = load_season(real_file)
    init_season(db_path, season)
    return season


def worker_lock(db_path):
    """An open fd holding the database's exclusive worker lock, or None when another process has it.

    The holder's pid is written into `<db>.worker.lock`. Closing the fd releases the lock.
    """
    fd = os.open(f"{db_path}.worker.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except BaseException:
        os.close(fd)
        raise
    return fd


def heartbeat_path(db_path):
    """The file the worker rewrites at each tick: `<UTC ISO time> <pid>` (docs/RUNNER.md "Worker")."""
    return Path(f"{db_path}.worker.heartbeat")


def worker_lock_holder(db_path):
    """(held, pid): whether a process holds the database's worker lock, and the pid it wrote.

    Creates nothing. pid is None when it is not held or the file holds no pid yet.
    """
    path = f"{db_path}.worker.lock"
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False, None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            text = os.read(fd, 64).decode("ascii", "replace").strip()
            return True, int(text) if text.isdigit() else None
        return False, None
    finally:
        os.close(fd)


def _same_file(a, b):
    if a.resolve() == b.resolve():
        return True
    return a.exists() and b.exists() and os.path.samefile(a, b)


def reset_test_season(name, season_file, db_path, real_file, real_db, now):
    """Archive the test database and season file to <db folder>/archive/, then init the test season.

    Returns (archive database path, new season). Refuses with nothing moved, created or changed
    for the real season, a database that is the real one, a running worker, no test database or
    a taken archive name.
    """
    season_file, db_path, real_db = Path(season_file), Path(db_path), Path(real_db)
    now = _utc_now(now)
    if name != "test":
        raise SeasonRefused("reset only works on the test season; the real season database is never reset")
    if _same_file(db_path, real_db):
        raise SeasonRefused(f"{db_path} is the real season database: it is never reset")
    held, pid = worker_lock_holder(db_path)
    if held:
        raise SeasonRefused(_worker_running(db_path, pid))
    _check_reset(db_path, real_file, now)
    lock = worker_lock(db_path)
    if lock is None:
        raise SeasonRefused(_worker_running(db_path, worker_lock_holder(db_path)[1]))
    try:
        archive = _check_reset(db_path, real_file, now)
        conn = ledger.connect(db_path)
        try:
            busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        finally:
            conn.close()
        if busy:
            raise SeasonRefused(f"{db_path} is in use by another process: stop it, then reset")
        archive.parent.mkdir(parents=True, exist_ok=True)
        os.rename(db_path, archive)
        for suffix in ("-wal", "-shm"):
            if os.path.lexists(f"{db_path}{suffix}"):
                os.rename(f"{db_path}{suffix}", f"{archive}{suffix}")
        if os.path.lexists(season_file):
            os.rename(season_file, archive.with_suffix(".toml"))
        season = init_test_season(season_file, db_path, real_file, now)
    finally:
        os.close(lock)
    return archive, season


def _worker_running(db_path, pid):
    return f"a worker is running on {db_path} (pid {pid if pid is not None else 'unknown'}): stop it first"


def _check_reset(db_path, real_file, now):
    """The archive database path, after the checks that need no lock. Raises SeasonRefused."""
    if not db_path.exists():
        raise SeasonRefused(f"nothing to reset: there is no test database at {db_path}: use init")
    archive = db_path.parent / "archive" / f"test-{now:%Y%m%dT%H%M%SZ}.db"
    for path in (archive, Path(f"{archive}-wal"), Path(f"{archive}-shm"), archive.with_suffix(".toml")):
        if os.path.lexists(path):
            raise SeasonRefused(f"archive file {path} already exists: try again in a second")
    real = load_season(real_file)
    if now >= real.start.astimezone(UTC):
        raise SeasonRefused(f"the real season starts {real.start:%Y-%m-%d %H:%M} ET: no test season from then on")
    return archive
