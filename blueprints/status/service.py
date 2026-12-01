"""What the status page shows: the worker, the runs, the backups and the recorded failures.

Read-only, like the leaderboard (docs/LEADERBOARD.md "Read-only"): plain SELECTs
on `engine.ledger.connect`, the heartbeat file read as text and the backup
folder listed. No table, row, file or lock is created or taken: the worker is
judged by its heartbeat file, never by `worker_lock_holder`. The registry is
built only to read the strategies' schedules: no strategy runs, and no market
data or model is called. The caller passes the season, its file, the database
and the clock.
"""
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from blueprints.leaderboard.service import (
    _coord,
    _printable,
    _tables,
    _utc_now,
    fmt_time,
    overdue,
)
from engine.backup import backup_time, latest_backup
from engine.ledger import connect
from engine.registry import build_registry
from engine.schedule import slots
from engine.season import heartbeat_path
from engine.valuation import valuation_slots
from marketdata.calendar import NEW_YORK, MarketCalendar

HEARTBEAT_LIMIT = timedelta(seconds=60)  # four ticks
BACKUP_LIMIT = timedelta(hours=26)
LOOKAHEAD = timedelta(days=35)
LIMIT = 20
DATA_FAILURES = ("missing_quote", "stale_quote")
SNAPSHOT_FAILURES = ("stale", "missed")
DAY = timedelta(hours=24)  # the health tiles' window
WEEK = timedelta(days=7)  # the run timeline's window
MARGIN = timedelta(hours=1)  # text pre-filter margin; the window itself is checked on parsed times
ONE_MICROSECOND = timedelta(microseconds=1)
# Timeline marks are painted in this order, so a failure is never hidden under later ok runs.
SEVERITY = {"ok": 0, "running": 1, "missed": 2, "interrupted": 2, "error": 3}
# Day labels (5 characters, centred) this close to an end would cross the edge or the `now` label, in %.
# A narrow track (900 px wide windows and less) has a day every 40 px or so, which fits a centred label
# but not a left-aligned one, so it also leaves out the label of a midnight at the left edge.
EDGE_START = Decimal(4)
NOW_ROOM = Decimal(93)
NOW_ROOM_NARROW = Decimal(85)


def _clean(row):
    """A row as a dict, its outside text made encodable (a lone surrogate is shown escaped)."""
    return {k: _printable(v) if isinstance(v, str) else v for k, v in row.items()}


def _dicts(conn, sql, params=()):
    cursor = conn.execute(sql, params)
    names = [d[0] for d in cursor.description]
    return [_clean(dict(zip(names, row, strict=True))) for row in cursor.fetchall()]


def worker_state(path, now):
    """`running`, `not_responding` or `stopped` from the heartbeat file, with its time and pid."""
    try:
        text = Path(path).read_text(encoding="ascii")
    except FileNotFoundError:
        return {"state": "stopped", "at": None, "pid": None, "unreadable": False}
    except (OSError, UnicodeDecodeError):
        return {"state": "not_responding", "at": None, "pid": None, "unreadable": True}
    parts = text.split()
    at = None
    if len(parts) == 2 and parts[1].isdigit():
        try:
            at = datetime.fromisoformat(parts[0])
        except ValueError:
            at = None
    if at is None or at.tzinfo is None or at.utcoffset() is None:
        return {"state": "not_responding", "at": None, "pid": None, "unreadable": True}
    at = at.astimezone(UTC)
    state = "running" if now - at <= HEARTBEAT_LIMIT else "not_responding"
    return {"state": state, "at": at, "pid": int(parts[1]), "unreadable": False}


def next_slot(schedules, calendar, season, now):
    """(slot time, schedule name) of the earliest slot in [max(now, start), end), up to LOOKAHEAD ahead, or None."""
    low = max(now, season.start.astimezone(UTC))
    high = min(season.end.astimezone(UTC), low + LOOKAHEAD)
    best = None
    if low < high:
        for schedule in schedules:
            found = slots(schedule, calendar, low, high)
            if found and (best is None or found[0] < best[0]):
                best = (found[0], schedule.name)
    return best


def _runs(conn, tables, season, now):
    registry = build_registry(season)
    calendar = MarketCalendar()
    rows = []
    for entry in registry.entries():
        last = None
        if "runs" in tables:
            found = _dicts(conn, "SELECT schedule, slot_at, status FROM runs WHERE competitor_id = ?"
                           " AND slot_at IS NOT NULL ORDER BY slot_at DESC, id DESC LIMIT 1", (entry.competitor_id,))
            last = found[0] if found else None
        upcoming = None
        if entry.implemented:
            upcoming = next_slot(registry.strategy(entry.competitor_id).schedules, calendar, season, now)
        rows.append({"competitor_id": entry.competitor_id, "name": entry.name, "implemented": entry.implemented,
                     "last": last, "next": upcoming})
    return rows


def _valuations(conn, tables, season, now):
    low = max(now, season.start.astimezone(UTC))
    high = min(season.end.astimezone(UTC) + timedelta(microseconds=1), low + LOOKAHEAD)
    upcoming = valuation_slots(season, low, high) if low < high else []
    result = {"next": upcoming[0] if upcoming else None, "latest": None,
              "counts": dict.fromkeys(SNAPSHOT_FAILURES, 0), "failures": []}
    if "valuations" in tables:
        found = _dicts(conn, "SELECT at, status FROM valuations ORDER BY at DESC LIMIT 1")
        result["latest"] = found[0] if found else None
        marks = ", ".join("?" * len(SNAPSHOT_FAILURES))
        result["counts"].update(conn.execute(
            f"SELECT status, COUNT(*) FROM valuations WHERE status IN ({marks}) GROUP BY status",
            SNAPSHOT_FAILURES).fetchall())
        result["failures"] = _dicts(conn, f"SELECT at, status, trigger FROM valuations WHERE status IN ({marks})"
                                    " ORDER BY at DESC LIMIT ?", (*SNAPSHOT_FAILURES, LIMIT))
    return result


def _backups(db_path, season_file, season, now):
    """The newest backup; a season file or backup .toml that cannot be read is one `error:` line in the card.

    A backups folder that cannot be listed reads as empty (`Path.glob` drops the error): `No backup yet`.
    """
    try:
        path = latest_backup(db_path, season_file)
    except OSError as exc:  # an unreadable season file or backup .toml: the rest of the page still shows
        return {"path": None, "at": None, "overdue": False,
                "error": _printable(" ".join(f"error: {exc}".split()))}
    at = None if path is None else backup_time(path)
    since = at or season.start.astimezone(UTC)
    overdue = now >= season.start.astimezone(UTC) and now - since > BACKUP_LIMIT
    return {"path": None if path is None else _printable(str(path)), "at": at, "overdue": overdue, "error": None}


def _errors(conn, tables):
    if "runs" not in tables:
        return []
    return _dicts(conn, "SELECT created_at, competitor_id, schedule, status, error FROM runs"
                  " WHERE status IN ('error', 'interrupted') ORDER BY id DESC LIMIT ?", (LIMIT,))


def _order_failures(conn, tables):
    counts = dict.fromkeys(DATA_FAILURES, 0)
    if not {"runs", "run_orders"} <= tables:
        return counts, []
    marks = ", ".join("?" * len(DATA_FAILURES))
    counts.update(conn.execute(f"SELECT reject_reason, COUNT(*) FROM run_orders WHERE reject_reason IN ({marks})"
                               " GROUP BY reject_reason", DATA_FAILURES).fetchall())
    rows = _dicts(conn, "SELECT r.created_at, r.competitor_id, r.schedule, o.symbol, o.asset_class, o.reject_reason"
                  f" FROM run_orders o JOIN runs r ON r.id = o.run_id WHERE o.reject_reason IN ({marks})"
                  " ORDER BY o.id DESC LIMIT ?", (*DATA_FAILURES, LIMIT))
    return counts, rows


def _model_failures(conn, tables):
    if "llm_calls" not in tables:
        return [], []
    slots_ = _dicts(conn, "SELECT slot, COUNT(*) AS calls, SUM(outcome != 'ok') AS failed FROM llm_calls"
                    " GROUP BY slot ORDER BY slot")
    rows = _dicts(conn, "SELECT created_at, competitor_id, slot, provider, model, outcome, error FROM llm_calls"
                  " WHERE outcome != 'ok' ORDER BY id DESC LIMIT ?", (LIMIT,))
    return slots_, rows


def _within(text, start, now):
    at = datetime.fromisoformat(text).astimezone(UTC)
    return start <= at <= now


def health(conn, tables, season, now, worker, valuations, backups):
    """The six health tiles: a tone (success, warning, danger or muted) and what each line shows.

    "Last 24 h" is [now - 24 h, now] by the page clock, in UTC.
    """
    now = now.astimezone(UTC)
    start = now - DAY
    bound = (start - MARGIN).isoformat()
    worker_tone = {"running": "success", "not_responding": "danger", "stopped": "warning"}[worker["state"]]

    late = overdue(conn, tables, season, now)
    latest = valuations["latest"]
    if late is not None:
        valuation_tone = "danger"
    elif latest is None:
        valuation_tone = "muted"
    else:
        valuation_tone = "success" if latest["status"] == "ok" else "warning"

    failed = missed = 0
    if "runs" in tables:
        for status, created_at in conn.execute(
                "SELECT status, created_at FROM runs WHERE status IN ('error', 'interrupted', 'missed')"
                " AND created_at >= ?", (bound,)):
            if _within(created_at, start, now):
                if status == "missed":
                    missed += 1
                else:
                    failed += 1
    runs_tone = "danger" if failed else "warning" if missed else "success"

    if backups["error"]:
        backup_tone = "danger"
    elif backups["overdue"]:
        backup_tone = "warning"
    else:
        backup_tone = "success" if backups["at"] else "muted"

    orders = snapshots = 0
    if {"runs", "run_orders"} <= tables:
        marks = ", ".join("?" * len(DATA_FAILURES))
        orders = sum(1 for (created_at,) in conn.execute(
            f"SELECT r.created_at FROM run_orders o JOIN runs r ON r.id = o.run_id WHERE o.reject_reason IN ({marks})"
            " AND r.created_at >= ?", (*DATA_FAILURES, bound)) if _within(created_at, start, now))
    if "valuations" in tables:
        marks = ", ".join("?" * len(SNAPSHOT_FAILURES))
        snapshots = sum(1 for (at,) in conn.execute(
            f"SELECT at FROM valuations WHERE status IN ({marks}) AND at >= ?", (*SNAPSHOT_FAILURES, bound))
            if _within(at, start, now))

    calls = call_failures = 0
    if "llm_calls" in tables:
        for outcome, created_at in conn.execute("SELECT outcome, created_at FROM llm_calls WHERE created_at >= ?",
                                                (bound,)):
            if _within(created_at, start, now):
                calls += 1
                call_failures += outcome != "ok"

    return {
        "worker": {"tone": worker_tone},
        "snapshots": {"tone": valuation_tone, "overdue": late, "latest": latest},
        "runs": {"tone": runs_tone, "failed": failed, "missed": missed, "table": "runs" in tables},
        "backups": {"tone": backup_tone},
        "data": {"tone": "warning" if orders + snapshots else "success", "orders": orders, "snapshots": snapshots},
        "models": {"tone": "warning" if call_failures else "success", "failed": call_failures, "calls": calls,
                   "table": "llm_calls" in tables},
    }


def _midnights(start, now):
    """Every New York midnight in [start, now], as UTC times."""
    day = start.astimezone(NEW_YORK).date()
    found = []
    while day <= now.astimezone(NEW_YORK).date():
        midnight = datetime.combine(day, time(0), tzinfo=NEW_YORK).astimezone(UTC)
        if start <= midnight <= now:
            found.append(midnight)
        day += timedelta(days=1)
    return found


def timeline(conn, tables, season, now):
    """One lane per competitor (season order) of its runs over [now - 7 days, now], by slot time (created
    time for a manual run), each placed as a % of the window and painted ok first, error last. Day labels
    near the left edge are left-aligned (left out on a narrow track); those that would reach the `now` label are
    left out (from further away on a narrow track)."""
    now = now.astimezone(UTC)
    start = now - WEEK
    span = Decimal(WEEK // ONE_MICROSECOND)

    def left(at):
        return _coord(Decimal((at - start) // ONE_MICROSECOND) * 100 / span)

    lanes = {c.id: {"competitor_id": c.id, "name": c.name, "marks": []} for c in season.competitors}
    count = 0
    if "runs" in tables:
        for cid, schedule, slot_at, created_at, status, dry_run in conn.execute(
                "SELECT competitor_id, schedule, slot_at, created_at, status, dry_run FROM runs"
                " WHERE COALESCE(slot_at, created_at) >= ? ORDER BY id", ((start - MARGIN).isoformat(),)):
            at = datetime.fromisoformat(slot_at or created_at).astimezone(UTC)
            if cid not in lanes or not start <= at <= now:
                continue
            schedule, status = _printable(schedule), _printable(status)
            lanes[cid]["marks"].append({
                "left": left(at), "status": status, "dry_run": bool(dry_run),
                "title": f"{cid} {schedule} {fmt_time(at)} {status}{' dry run' if dry_run else ''}",
            })
            count += 1
    for lane in lanes.values():
        lane["marks"].sort(key=lambda m: SEVERITY.get(m["status"], 0))
    ticks = []
    for midnight in _midnights(start, now):
        at = left(midnight)
        ticks.append({"left": at, "label": f"{midnight.astimezone(NEW_YORK):%m-%d}",
                      "start": Decimal(at) < EDGE_START, "label_shown": Decimal(at) <= NOW_ROOM,
                      "narrow_shown": EDGE_START <= Decimal(at) <= NOW_ROOM_NARROW})
    return {"lanes": list(lanes.values()), "count": count, "ticks": ticks}


def status_page(db_path, season_file, season, clock):
    """Everything the status page shows."""
    now = _utc_now(clock)
    with closing(connect(db_path)) as conn:
        ids = {row[0] for row in conn.execute("SELECT id FROM competitors")}
        for c in season.competitors:  # the same check and message as engine.metrics (the leaderboard)
            if c.id not in ids:
                raise ValueError(f"database {db_path} has no competitor {c.id!r}; check --db and --season")
        tables = _tables(conn)
        runs = _runs(conn, tables, season, now)
        valuations = _valuations(conn, tables, season, now)
        errors = _errors(conn, tables)
        order_counts, order_failures = _order_failures(conn, tables)
        model_slots, model_failures = _model_failures(conn, tables)
        worker = worker_state(heartbeat_path(db_path), now)
        backups = _backups(db_path, season_file, season, now)
        tiles = health(conn, tables, season, now, worker, valuations, backups)
        runs_timeline = timeline(conn, tables, season, now)
    return {
        "worker": worker,
        "health": tiles,
        "timeline": runs_timeline,
        "runs": runs,
        "valuations": valuations,
        "backups": backups,
        "errors": errors,
        "data": {"counts": {**order_counts, **valuations["counts"]}, "orders": order_failures,
                 "snapshots": valuations["failures"]},
        "models": {"slots": model_slots, "failures": model_failures},
    }
