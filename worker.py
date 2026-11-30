"""The scheduler process: runs every implemented strategy on its schedules and takes the snapshots.

Run from the repo root: venv/bin/python worker.py [--db PATH [--season config/season.toml]]
Without --db it runs the active season (SEASON in .env). One worker per database:
it holds `<db>.worker.lock` while it runs, writes `<db>.worker.heartbeat` at each
tick and takes the daily backup. Importing this module starts nothing.
"""
import argparse
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import config
from engine.backup import Backups, daily_time
from engine.registry import build_registry
from engine.runner import Runner
from engine.schedule import slots
from engine.season import (
    heartbeat_path,
    load_season,
    season_paths,
    worker_lock,
    worker_lock_holder,
)
from engine.valuation import Valuer, valuation_slots
from llm.client import LLMClient
from llm.models import load_models
from llm.usage import UsageStore
from marketdata.alpaca import AlpacaProvider
from marketdata.base import MarketDataError
from marketdata.cache import CachedProvider
from marketdata.calendar import MarketCalendar

logger = logging.getLogger("worker")

TICK_SECONDS = 15
DEFAULT_SEASON = ROOT / "config" / "season.toml"
MODELS_FILE = ROOT / "config" / "models.toml"
ONE_MICROSECOND = timedelta(microseconds=1)
BACKUP_RETRY = timedelta(minutes=10)  # at most one backup attempt per 10 minutes
# What a bad --season file or --db file raises while the worker or command starts.
SETUP_ERRORS = (OSError, ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error)


class LockedProvider:
    """Serialises calls to a market data provider shared by several threads."""

    def __init__(self, provider):
        self.calendar = provider.calendar
        self._provider = provider
        self._lock = threading.Lock()

    def latest_quotes(self, symbols, asset_class):
        with self._lock:
            return self._provider.latest_quotes(symbols, asset_class)

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        with self._lock:
            return self._provider.daily_bars(symbols, asset_class, start, end, adjustment=adjustment)

    def option_chain(self, underlying, kind, expiry_from, expiry_to, strike_low, strike_high):
        with self._lock:
            return self._provider.option_chain(underlying, kind, expiry_from, expiry_to, strike_low, strike_high)


class NoKeysProvider:
    """Stands in for Alpaca when the keys are empty: every request fails."""

    def __init__(self):
        self.calendar = MarketCalendar()

    def latest_quotes(self, symbols, asset_class):
        raise MarketDataError("Alpaca keys missing: set ALPACA_KEY1 and ALPACA_SECRET1 in .env")

    def daily_bars(self, symbols, asset_class, start, end, adjustment="split"):
        raise MarketDataError("Alpaca keys missing: set ALPACA_KEY1 and ALPACA_SECRET1 in .env")

    def option_chain(self, underlying, kind, expiry_from, expiry_to, strike_low, strike_high):
        raise MarketDataError("Alpaca keys missing: set ALPACA_KEY1 and ALPACA_SECRET1 in .env")


def build_market_data(clock, out=print):
    """The market data setup shared by the worker and scripts/run_strategy.py."""
    if not config.ALPACA_KEY1 or not config.ALPACA_SECRET1:
        out("warning: ALPACA_KEY1 and ALPACA_SECRET1 are not set in .env: every quote will be missing")
        provider = NoKeysProvider()
    else:
        provider = AlpacaProvider(config.ALPACA_KEY1, config.ALPACA_SECRET1, config.ALPACA_FEED,
                                  options_feed=config.ALPACA_OPTIONS_FEED)
    return LockedProvider(CachedProvider(provider, now=clock))


class RunLLM:
    """One run's LLM client. close() closes its UsageStore (and the HTTP session it made)."""

    def __init__(self, client, usage, owns_session):
        self.client = client
        self.usage = usage
        self.owns_session = owns_session

    def complete_json(self, *args, **kwargs):
        return self.client.complete_json(*args, **kwargs)

    def close(self):
        try:
            self.usage.close()
        finally:
            if self.owns_session:
                self.client.session.close()


def build_llm(db_path, clock, keys=None, session=None):
    """The Runner's `llm` factory, shared by the worker and scripts/run_strategy.py.

    Loads config/models.toml now, so a bad file fails at startup. Each call makes a
    client with its own UsageStore (one sqlite connection per run and thread).
    `keys` and `session` are for tests: by default keys come from config.py.
    """
    try:
        models = load_models(MODELS_FILE)
    except ValueError as exc:  # a TOML syntax error does not name the file
        raise ValueError(f"{MODELS_FILE}: {exc}") from None

    def factory():
        usage = UsageStore(db_path, clock)
        try:
            client = LLMClient(models, keys=keys, usage=usage, clock=clock, session=session)
        except BaseException:
            usage.close()
            raise
        return RunLLM(client, usage, session is None)

    return factory


def one_line(text):
    return " ".join(str(text).split())


def print_registry(season, db_path, registry, out=print):
    out(one_line(f"season {season.name}, database {db_path}"))
    for entry in registry.entries():
        out(one_line(f"{entry.competitor_id} {'implemented' if entry.implemented else 'not implemented'}"))


def keep_awake(out=print):
    """Start caffeinate until this process exits (-w), so the Mac does not sleep while the worker runs."""
    path = shutil.which("caffeinate")
    if path is None:
        out("warning: caffeinate not found: the Mac may sleep while the worker runs")
        return None
    proc = subprocess.Popen([path, "-i", "-s", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out("keeping the Mac awake with caffeinate")
    return proc


def write_heartbeat(path, now):
    """Write `<UTC ISO time> <pid>` to `path` through a temporary file in the same folder."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(f"{now.astimezone(UTC).isoformat()} {os.getpid()}\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def run_loop(worker, stop, heartbeat, clock, wait=TICK_SECONDS):
    """Until `stop` is set: write the heartbeat, tick, wait. Neither failing stops the loop."""
    while not stop.is_set():
        try:
            write_heartbeat(heartbeat, clock())
        except Exception:
            logger.exception("could not write the heartbeat %s", heartbeat)
        try:
            worker.tick()
        except Exception:
            logger.exception("tick failed")
        stop.wait(wait)


class Worker:
    def __init__(self, runner, registry, season, clock, executor=None, valuer=None, backups=None):
        """`valuer`: the Valuer taking the scheduled snapshots, or None for none.
        `backups`: the engine.backup.Backups taking the daily backup, or None for none."""
        self.runner = runner
        self.registry = registry
        self.season = season
        self.clock = clock
        self.valuer = valuer
        self.backups = backups
        self._ids = registry.implemented()
        workers = len(self._ids) + (valuer is not None) + (backups is not None)
        self.executor = executor or ThreadPoolExecutor(max_workers=max(1, workers))
        self._jobs = {}  # competitor id -> Future of its job in flight
        self._valuation_job = None  # Future of the valuation job in flight
        self._backup_job = None  # Future of the backup job in flight
        self._backup_tried = None  # when the newest backup job was submitted (UTC); None after a success

    def _now(self):
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock returned a naive datetime")
        return now

    def due_slots(self, competitor_id, now):
        """(slot_at, schedule name) for every slot not yet recorded, in time then schedule order."""
        strategy = self.registry.strategy(competitor_id)
        calendar = self.runner.market_data.calendar
        due = []
        for index, schedule in enumerate(strategy.schedules):
            start = self.season.start
            last = self.runner.last_slot_at(competitor_id, schedule.name)
            if last is not None:
                start = max(start, last + ONE_MICROSECOND)
            end = min(self.season.end, now + ONE_MICROSECOND)
            if start < end:
                due.extend((s, index, schedule.name) for s in slots(schedule, calendar, start, end))
        due.sort()
        return [(s, name) for s, _, name in due]

    def tick(self):
        """Submit one job per idle strategy that has due slots."""
        # UTC: New York datetimes compare and add by wall time around the fall back.
        now = self._now().astimezone(UTC)
        for competitor_id in self._ids:
            job = self._jobs.get(competitor_id)
            if job is not None and not job.done():
                continue
            try:
                due = self.due_slots(competitor_id, now)
            except Exception:
                logger.exception("could not compute due slots for %s", competitor_id)
                continue
            if due:
                self._jobs[competitor_id] = self.executor.submit(self._run_due, competitor_id, due)
        self._tick_valuations(now)
        self._tick_backup(now)

    def due_valuations(self, now):
        """Every scheduled snapshot time after the newest scheduled one, up to min(now, season end),
        that has no valuations row yet (a manual snapshot at that time counts), oldest first."""
        # UTC: New York datetimes compare and add by wall time around the fall back.
        now = now.astimezone(UTC)
        start = self.season.start.astimezone(UTC)
        last = self.valuer.last_scheduled_at()
        if last is not None:
            start = max(start, last + ONE_MICROSECOND)
        end = min(self.season.end.astimezone(UTC), now) + ONE_MICROSECOND
        if start >= end:
            return []
        recorded = self.valuer.recorded_times(start)
        return [at for at in valuation_slots(self.season, start, end) if at not in recorded]

    def _tick_valuations(self, now):
        if self.valuer is None:
            return
        job = self._valuation_job
        if job is not None and not job.done():
            return
        try:
            due = self.due_valuations(now)
        except Exception:
            logger.exception("could not compute due valuations")
            return
        if due:
            self._valuation_job = self.executor.submit(self._run_valuations, due)

    def _run_valuations(self, due):
        try:
            for at in due:
                result = self.valuer.snapshot_slot(at)
                logger.info("%s", one_line(f"valuation {at.isoformat()} {result.status}"))
        except Exception:
            logger.exception("valuation job failed")

    def backup_due(self, now):
        """True when no backup is newer than the most recent 17:00 ET, from the first one at or
        after the season start. A day the worker missed is caught up once, not once per day."""
        at = daily_time(now)
        if at < self.season.start.astimezone(UTC):
            return False
        latest = self.backups.latest_at()
        return latest is None or latest < at

    def _tick_backup(self, now):
        if self.backups is None:
            return
        job = self._backup_job
        if job is not None and not job.done():
            return
        if self._backup_tried is not None and now < self._backup_tried + BACKUP_RETRY:
            return
        try:
            due = self.backup_due(now)
        except Exception:
            logger.exception("could not check the backups")
            return
        if due:
            self._backup_tried = now
            self._backup_job = self.executor.submit(self._run_backup)

    def _run_backup(self):
        try:
            path = self.backups.take(self._now())
        except Exception:
            logger.exception("backup failed")  # the next attempt waits BACKUP_RETRY from this one's submit
            return
        self._backup_tried = None  # the 10-minute wait is for retries after a failure only
        logger.info("%s", one_line(f"backup {path}"))

    def _run_due(self, competitor_id, due):
        try:
            for slot_at, schedule_name in due:
                result = self.runner.run_slot(competitor_id, schedule_name, slot_at)
                line = f"{competitor_id} {schedule_name} {slot_at.isoformat()} {result.status}"
                if result.error:
                    line += f" {result.error}"
                logger.info("%s", one_line(line))
                if result.status == "busy":
                    break  # a manual run holds the lock: retry from this slot next tick
        except Exception:
            logger.exception("job for %s failed", competitor_id)

    def shutdown(self):
        """Wait for the runs in progress."""
        self.executor.shutdown(wait=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run every implemented strategy on its schedules.")
    parser.add_argument("--db", help="season database (must exist; default: the active season's)")
    parser.add_argument("--season", help="season file (needs --db; default with --db: config/season.toml)")
    args = parser.parse_args(argv)
    if args.db is None:
        if args.season is not None:
            print("error: --season needs --db", file=sys.stderr)
            return 2
        season_file, db_path = season_paths(config.SEASON)
        missing = f"error: no database at {db_path}: run venv/bin/python scripts/season.py init"
    else:
        season_file, db_path = args.season or DEFAULT_SEASON, args.db
        missing = f"error: no database at {db_path}"
    if not Path(db_path).is_file():
        print(one_line(missing), file=sys.stderr)
        return 2
    lock = worker_lock(db_path)
    if lock is None:
        _held, pid = worker_lock_holder(db_path)
        print(one_line(f"error: another worker is running on {db_path} (pid {pid if pid is not None else 'unknown'})"),
              file=sys.stderr)
        return 2
    try:
        return _run(season_file, db_path)
    finally:
        os.close(lock)


def _run(season_file, db_path):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    def out(line):
        print(line, flush=True)

    def clock():
        return datetime.now(UTC)

    try:
        season = load_season(season_file)
        registry = build_registry(season)
        llm = build_llm(db_path, clock)
        print_registry(season, db_path, registry, out)
        market_data = build_market_data(clock, out)
        runner = Runner(db_path, season, registry, market_data, clock, llm)
        valuer = Valuer(db_path, season, market_data, clock)
    except (*SETUP_ERRORS, RuntimeError) as exc:  # RuntimeError: the database schema version
        print(one_line(f"error: {exc}"), file=sys.stderr)
        return 2
    worker = Worker(runner, registry, season, clock, valuer=valuer, backups=Backups(db_path, season_file, season))
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    keep_awake(out)
    heartbeat = heartbeat_path(db_path)
    run_loop(worker, stop, heartbeat, clock)
    out("stopping: waiting for runs in progress")
    worker.shutdown()
    try:
        heartbeat.unlink(missing_ok=True)
    except OSError:
        logger.exception("could not remove the heartbeat %s", heartbeat)
    return 0


if __name__ == "__main__":
    sys.exit(main())
