"""What the leaderboard and competitor pages show, read from a season database.

Read-only: no table, row, file or directory is ever created or changed. The
caller passes the season, the database path and the clock; nothing here loads a
season file. The rules are in docs/LEADERBOARD.md.
"""
import json
import re
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from engine import metrics
from engine.ledger import Ledger, connect
from engine.options import is_due, parse_contract
from engine.registry import Registry
from engine.runner import Runner
from engine.strategy import _decode
from engine.valuation import LATE_LIMIT, valuation_slots
from llm.client import parse_reply
from llm.errors import InvalidReplyError
from marketdata.calendar import NEW_YORK, MarketCalendar
from strategies import IMPLEMENTATIONS

RUNNER_TABLES = {"runs", "run_orders", "run_rejections", "run_reports", "strategy_state"}
RUN_LIMIT = 50
ERROR_LIMIT = 20
NONE = "—"
CENT = Decimal("0.01")
COST_PLACES = Decimal("0.0001")
ONE_MICROSECOND = timedelta(microseconds=1)

# ---- number formats ----


def _decimal(value):
    return value if isinstance(value, Decimal) else Decimal(value)


def fmt_money(value):
    """`$1,234.56`, `-$1,234.56`; rounded half up to cents."""
    if value is None:
        return NONE
    amount = _decimal(value).quantize(CENT, ROUND_HALF_UP)
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,.2f}"


def fmt_signed_pct(value):
    """`+1.23%`, `-0.50%`, `0.00%`."""
    if value is None:
        return NONE
    amount = _decimal(value).quantize(CENT, ROUND_HALF_UP)
    if amount == 0:
        return "0.00%"
    return f"{'+' if amount > 0 else '-'}{abs(amount):.2f}%"


def fmt_pct(value):
    """`3.21%`, unsigned."""
    if value is None:
        return NONE
    return f"{_decimal(value).quantize(CENT, ROUND_HALF_UP):.2f}%"


def fmt_int(value):
    if value is None:
        return NONE
    return f"{value:,}"


def fmt_cost(value):
    """AI cost in dollars to 4 places, rounded half up: `$0.0123`."""
    if value is None:
        return NONE
    return f"${_decimal(value).quantize(COST_PLACES, ROUND_HALF_UP):,.4f}"


def fmt_decimal(value):
    """A quantity or price as its exact Decimal text."""
    if value is None:
        return NONE
    return str(value)


def fmt_time(value):
    """A time (aware datetime or UTC ISO text) in New York: `YYYY-MM-DD HH:MM ET`."""
    if value is None:
        return NONE
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return f"{value.astimezone(NEW_YORK):%Y-%m-%d %H:%M} ET"


FORMATS = {
    "money": fmt_money, "signed_pct": fmt_signed_pct, "pct": fmt_pct, "int": fmt_int,
    "cost": fmt_cost, "decimal": fmt_decimal, "et": fmt_time,
}

# ---- season and status ----


def _utc_now(clock):
    now = clock()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("clock returned a naive datetime")
    return now.astimezone(UTC)


def season_state(season, now):
    """`pre`, `running` or `ended`, compared in UTC."""
    now = now.astimezone(UTC)
    if now < season.start.astimezone(UTC):
        return "pre"
    if now < season.end.astimezone(UTC):
        return "running"
    return "ended"


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _status(conn, tables, season, board, now):
    """The status lines shared by both pages."""
    status = {
        "as_of": board["as_of"], "stale": board["stale"], "last_run": None, "overdue": None,
        "missed_snapshots": 0, "last_missed": None, "missed_runs": 0,
    }
    if "runs" in tables:
        status["last_run"] = conn.execute("SELECT MAX(created_at) FROM runs").fetchone()[0]
        status["missed_runs"] = conn.execute("SELECT COUNT(*) FROM runs WHERE status = 'missed'").fetchone()[0]
    has_valuations = "valuations" in tables
    if has_valuations:
        status["missed_snapshots"], status["last_missed"] = conn.execute(
            "SELECT COUNT(*), MAX(at) FROM valuations WHERE status = 'missed'").fetchone()
    if now >= season.start.astimezone(UTC):
        due = valuation_slots(season, season.start, now - LATE_LIMIT + ONE_MICROSECOND)
        if due:
            t = due[-1]
            recorded = has_valuations and conn.execute(
                "SELECT 1 FROM valuations WHERE at = ?", (t.isoformat(),)).fetchone() is not None
            if not recorded:
                status["overdue"] = t
    return status


def _missed_runs(conn, tables):
    if "runs" not in tables:
        return {}
    return dict(conn.execute("SELECT competitor_id, COUNT(*) FROM runs WHERE status = 'missed'"
                             " GROUP BY competitor_id").fetchall())


def _rows(season, board, missed):
    """The leaderboard rows in metrics order, with the page's extra fields."""
    sources = {c.id: c.source for c in season.competitors}
    return [{**row, "source": sources[row["competitor_id"]],
             "implemented": row["competitor_id"] in IMPLEMENTATIONS,
             "missed_runs": missed.get(row["competitor_id"], 0)} for row in board["competitors"]]


def _read_common(db_path, season, clock):
    """(board, series, status, tables, missed runs by competitor) from the database."""
    now = _utc_now(clock)
    board = metrics.leaderboard(db_path, season)
    history = metrics.series(db_path, season)
    with closing(connect(db_path)) as conn:
        tables = _tables(conn)
        status = _status(conn, tables, season, board, now)
        missed = _missed_runs(conn, tables)
    return board, history, status, tables, missed


def leaderboard_page(db_path, season, clock):
    """Everything the leaderboard page shows."""
    board, history, status, _, missed = _read_common(db_path, season, clock)
    return {
        "status": status,
        "benchmark": board["benchmark"],
        "rows": _rows(season, board, missed),
        "chart": chart(season, history, [c.id for c in season.competitors]),
    }

# ---- season changes ----

CHANGE = re.compile(r"- (\d{4}-\d{2}-\d{2}) (\S+) (launch|fix|model|restore): (\S.*)")
SECTION = re.compile(r"#{1,2} ")


def season_changes(path):
    """The `## Entries` of docs/CHANGELOG-season.md: {"entries": readable ones newest first,
    then unreadable `- ` lines in file order, "error": one `error:` line or None}.

    A missing file has no entries. The file is only read.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"entries": [], "error": None}
    except (OSError, UnicodeDecodeError) as exc:
        return {"entries": [], "error": " ".join(f"error: {exc}".split())}
    readable, unreadable = [], []
    inside = False
    for index, line in enumerate(text.splitlines()):
        if SECTION.match(line):
            inside = line.strip() == "## Entries"
            continue
        if not inside or not line.startswith("- "):
            continue
        line = line.rstrip()
        match = CHANGE.fullmatch(line)
        try:
            day = date.fromisoformat(match[1]) if match else None
        except ValueError:
            day = None
        if day is None:
            unreadable.append({"raw": line})
        else:
            readable.append({"date": day, "tag": match[2], "kind": match[3], "text": match[4], "index": index})
    readable.sort(key=lambda e: (e["date"], e["index"]), reverse=True)
    return {"entries": readable + unreadable, "error": None}

# ---- competitor page ----


def _runner(db_path, season, tables, clock):
    """A Runner for reads, only when every runner table exists, so it creates nothing."""
    if not RUNNER_TABLES <= tables:
        return None
    return Runner(db_path, season, Registry((), {}), None, clock)


def competitor_page(db_path, season, competitor_id, clock):
    """Everything a competitor page shows. `competitor_id` must be a season competitor."""
    board, history, status, tables, missed = _read_common(db_path, season, clock)
    row = next(r for r in _rows(season, board, missed) if r["competitor_id"] == competitor_id)
    led = Ledger(db_path, season, MarketCalendar(), clock)
    try:
        cash = led.cash(competitor_id)
        positions = led.positions(competitor_id)
        fills = led.fills(competitor_id)[::-1]
        reserved = led.reserved_cash(competitor_id)
    finally:
        led.close()
    runner = _runner(db_path, season, tables, clock)
    page = {
        "status": status, "row": row, "cash": cash, "positions": positions,
        "chart": chart(season, history, [competitor_id]),
        "runs": [], "run_counts": {}, "errors": [], "scan": None, "wheel": None,
    }
    with closing(connect(db_path)) as conn:
        page["trades"] = _trades(conn, tables, runner, competitor_id, fills)
        if competitor_id == "wheel":
            page["wheel"] = wheel_cycles(conn, tables, competitor_id, positions, fills, reserved,
                                         _utc_now(clock))
        if runner is not None:
            page["run_counts"] = dict(conn.execute(
                "SELECT status, COUNT(*) FROM runs WHERE competitor_id = ? GROUP BY status ORDER BY status",
                (competitor_id,)).fetchall())
            page["errors"] = _dicts(conn, "SELECT id, schedule, slot_at, status, error, created_at FROM runs"
                                    " WHERE competitor_id = ? AND status IN ('error', 'interrupted')"
                                    " ORDER BY id DESC LIMIT ?", (competitor_id, ERROR_LIMIT))
    if runner is not None:
        page["runs"] = runner.runs(competitor_id, limit=RUN_LIMIT)
        if competitor_id == "oversold":
            page["scan"] = runner.latest_report("oversold", "scan")
    return page


def _dicts(conn, sql, params):
    cursor = conn.execute(sql, params)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _trades(conn, tables, runner, competitor_id, fills):
    """The fills, newest first, each with its run's schedule and a reason."""
    # Option settlements have no run: their reason is the journal note (`assigned: ...`).
    notes = dict(conn.execute(
        "SELECT f.id, j.note FROM fills f JOIN orders o ON o.id = f.order_id"
        " JOIN cash_journal j ON j.fill_id = f.id"
        " WHERE f.competitor_id = ? AND o.order_key LIKE 'settle:%' AND j.note IS NOT NULL",
        (competitor_id,)).fetchall())
    runs = {}
    if runner is not None:
        for order_id, run_id, seq, schedule in conn.execute(
                "SELECT o.ledger_order_id, o.run_id, o.seq, r.schedule FROM run_orders o"
                " JOIN runs r ON r.id = o.run_id WHERE r.competitor_id = ? AND o.ledger_order_id IS NOT NULL",
                (competitor_id,)):
            runs[order_id] = (run_id, seq, schedule)
    reports = {}
    trades = []
    for fill in fills:
        run = runs.get(fill["order_id"])
        reason = _text(notes.get(fill["id"]))
        if run is not None:
            run_id, seq, schedule = run
            if "llm_calls" in tables:
                reason = model_reason(_reply(conn, competitor_id, run_id), fill["symbol"], fill["side"])
            if reason is None:
                if run_id not in reports:
                    reports[run_id] = runner.run_report(run_id)
                reason = report_reason(reports[run_id], fill["symbol"], seq)
            if reason is None and schedule == "stops":
                reason = "stop loss"
        trades.append({
            **fill, "gross": metrics.dollars(fill["gross_cents"]),
            "realized": None if fill["realized_pnl_cents"] is None else metrics.dollars(fill["realized_pnl_cents"]),
            "schedule": None if run is None else run[2], "reason": reason,
        })
    return trades


def _reply(conn, competitor_id, run_id):
    row = conn.execute(
        "SELECT reply FROM llm_calls WHERE competitor_id = ? AND run_id = ? AND outcome = 'ok'"
        " ORDER BY id DESC LIMIT 1", (competitor_id, str(run_id))).fetchone()
    return None if row is None else row[0]


def _printable(text):
    # A lone surrogate (a JSON escape in a model reply) cannot be encoded into the page: escape it.
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _text(value):
    return _printable(value) if isinstance(value, str) and value else None


def model_reason(reply, symbol, side):
    """The model's reason for a fill from the run's ok reply text, or None (never an error)."""
    if not isinstance(reply, str):
        return None
    try:
        data = parse_reply(reply)
    except InvalidReplyError:
        return None
    trades = data.get("trades")
    if isinstance(trades, list):
        for item in trades:
            if (isinstance(item, dict) and isinstance(item.get("symbol"), str)
                    and isinstance(item.get("action"), str)
                    and item["symbol"].strip().upper() == symbol
                    and item["action"].strip().lower() == side):
                return _text(item.get("reason"))
        return None
    pick = data.get("symbol")
    if side == "buy" and isinstance(pick, str) and pick.strip().upper() == symbol:
        return _text(data.get("reason"))
    return None


def report_reason(report, symbol, seq):
    """The reason a run's report gives for a fill, or None."""
    if not isinstance(report, dict):
        return None
    kind = report.get("kind")
    if kind == "exits":
        for h in report.get("holdings") or []:
            if isinstance(h, dict) and h.get("symbol") == symbol and h.get("outcome") == "sell":
                return _printable(f"exit: {h.get('reason')}")
    elif kind == "scan":
        for c in report.get("candidates") or []:
            if isinstance(c, dict) and c.get("symbol") == symbol and c.get("outcome") == "buy":
                return _printable(f"oversold scan: rank {c.get('rank')}, Williams %R {c.get('williams_r')}")
    elif kind in ("checks", "open"):
        for o in report.get("orders") or []:
            if isinstance(o, dict) and o.get("seq") == seq:
                return _text(o.get("reason"))
    return None

# ---- wheel ----


def _premium(fills):
    """Net option premium of fills: option sell gross minus option buy gross, in dollars."""
    cents = sum(f["gross_cents"] if f["side"] == "sell" else -f["gross_cents"]
                for f in fills if f["asset_class"] == "option")
    return metrics.dollars(cents)


def wheel_cycles(conn, tables, competitor_id, positions, fills, reserved, now):
    """The wheel's Open cycles card: premium collected, collateral reserved and one row per cycle.

    The cycles come from the strategy's `cycles` state (a plain SELECT); everything
    else from the ledger reads the page already made.
    """
    cycles = {}
    if "strategy_state" in tables:
        row = conn.execute("SELECT value FROM strategy_state WHERE competitor_id = ? AND key = 'cycles'",
                           (competitor_id,)).fetchone()
        if row is not None:
            cycles = _decode(json.loads(row[0])) or {}
    calendar = MarketCalendar()
    today = now.astimezone(NEW_YORK).date()
    stocks = {p["symbol"]: p for p in positions if p["asset_class"] == "stock"}
    rows = []
    for underlying in sorted(cycles):
        cycle = cycles[underlying]
        started = datetime.fromisoformat(cycle["started_at"])
        option = None
        for p in positions:
            contract = parse_contract(p["symbol"]) if p["asset_class"] == "option" else None
            if contract is not None and contract.underlying == underlying:
                option = {"symbol": p["symbol"], "kind": contract.kind, "strike": contract.strike,
                          "expiry": contract.expiry, "contracts": -p["quantity"], "premium": -p["cost_basis"],
                          "awaiting": contract.expiry < today or is_due(calendar, contract, now)}
                break
        phase = "awaiting settlement" if option is not None and option["awaiting"] else cycle["phase"]
        mine = [f for f in fills if (c := parse_contract(f["symbol"])) is not None and f["asset_class"] == "option"
                and c.underlying == underlying and datetime.fromisoformat(f["filled_at"]) >= started]
        rows.append({"underlying": underlying, "started_at": started, "phase": phase, "option": option,
                     "stock": stocks.get(underlying), "premium": _premium(mine)})
    return {"premium": _premium(fills), "reserved": reserved, "cycles": rows}

# ---- chart ----


WIDTH, HEIGHT, PAD = 800, 300, 10
COLOURS = 5  # line-color-0..4 in base.css
DASHES = 3  # line-dash-0..2 in base.css
PLACES = Decimal("0.01")


def _coord(value):
    return str(value.quantize(PLACES, ROUND_HALF_UP))


def chart(season, history, competitor_ids):
    """The value chart of the benchmark and the given competitors, as SVG coordinates (Decimal only)."""
    names = {c.id: f"{c.name} ({c.market})" for c in season.competitors}  # names repeat across markets
    index = {c.id: i for i, c in enumerate(season.competitors)}
    lines = [("benchmark", "S&P 500 (SPY)", "line-benchmark", list(history["benchmark"]))]
    for cid in competitor_ids:
        i = index[cid]
        lines.append((cid, names[cid], f"line-color-{i % COLOURS} line-dash-{i // COLOURS % DASHES}",
                      [(at, value) for at, value, _stale in history["competitors"][cid]]))
    points = [p for _k, _l, _c, series in lines for p in series]
    if not points:
        return {"empty": True, "series": []}
    first, last = min(at for at, _v in points), max(at for at, _v in points)
    low, high = min(v for _a, v in points), max(v for _a, v in points)
    span = (last - first) // timedelta(seconds=1)
    width, height = Decimal(WIDTH - 2 * PAD), Decimal(HEIGHT - 2 * PAD)

    def xy(at, value):
        if span:
            x = PAD + Decimal((at - first) // timedelta(seconds=1)) * width / span
        else:
            x = Decimal(WIDTH) / 2
        y = HEIGHT - PAD - (value - low) * height / (high - low) if high != low else Decimal(HEIGHT) / 2
        return _coord(x), _coord(y)

    series = []
    for key, label, classes, values in lines:
        coords = [xy(at, value) for at, value in values]
        series.append({
            "key": key, "label": label, "classes": classes,
            "points": " ".join(f"{x},{y}" for x, y in coords) if len(coords) >= 2 else None,
            "dot": coords[0] if len(coords) == 1 else None,
        })
    return {
        "empty": False, "series": series, "width": WIDTH, "height": HEIGHT,
        "low": low, "high": high,
        "first": f"{first.astimezone(NEW_YORK):%Y-%m-%d}", "last": f"{last.astimezone(NEW_YORK):%Y-%m-%d}",
    }
