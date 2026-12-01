"""What the leaderboard, competitor, symbol and trade pages show, read from a season database.

Read-only: no table, row, file or directory is ever created or changed. The
caller passes the season, the database path and the clock; nothing here loads a
season file. The rules are in docs/LEADERBOARD.md.
"""
import json
import re
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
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


def _places(value):
    """The decimal places a Decimal needs to show itself exactly, at least 2."""
    return max(2, -value.normalize().as_tuple().exponent)


def _money_places(value, places):
    amount = value.quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,.{places}f}"


def fmt_price(value):
    """A market price as money with its own places, at least cents: `$0.1523`, `$210.29`."""
    if value is None:
        return NONE
    value = _decimal(value)
    return _money_places(value, _places(value))


def fmt_money_tick(value, step):
    """A money axis tick with as many places as its step needs, at least cents: `$0.155`."""
    return _money_places(value, _places(step))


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


LONG_TOKEN = 40  # longer than any real symbol (options: 18 to 21 characters) or model id (33)


def token_class(text):
    """`sym` keeps a symbol or model id on one line; `sym long` lets outside text longer than any real one wrap."""
    return "sym long" if text is not None and len(str(text)) > LONG_TOKEN else "sym"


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
    if "valuations" in tables:
        status["missed_snapshots"], status["last_missed"] = conn.execute(
            "SELECT COUNT(*), MAX(at) FROM valuations WHERE status = 'missed'").fetchone()
    status["overdue"] = overdue(conn, tables, season, now)
    return status


def overdue(conn, tables, season, now):
    """The newest scheduled snapshot time at least LATE_LIMIT old with no `valuations` row, or None."""
    if now < season.start.astimezone(UTC):
        return None
    due = valuation_slots(season, season.start, now - LATE_LIMIT + ONE_MICROSECOND)
    if not due:
        return None
    t = due[-1]
    recorded = "valuations" in tables and conn.execute(
        "SELECT 1 FROM valuations WHERE at = ?", (t.isoformat(),)).fetchone() is not None
    return None if recorded else t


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
    rows = _rows(season, board, missed)
    for row in rows:
        row["trend"] = sparkline([(at, v) for at, v, _stale in history["competitors"][row["competitor_id"]]])
        row["trend_sign"] = _sign(row["return_pct"])
    return {
        "status": status,
        "benchmark": board["benchmark"],
        "benchmark_trend": sparkline(history["benchmark"]),
        "rows": rows,
        "summary": summary(rows, board["benchmark"], status["as_of"]),
        "bars": return_bars(rows, board["benchmark"]),
        "chart": chart(season, history, [c.id for c in season.competitors], markets=True),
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
        start = led.starting_cash(competitor_id)
        positions = led.positions(competitor_id)
        fills = led.fills(competitor_id)[::-1]
        reserved = led.reserved_cash(competitor_id)
    finally:
        led.close()
    runner = _runner(db_path, season, tables, clock)
    page = {
        "status": status, "row": row, "cash": cash, "positions": positions,
        "chart": chart(season, history, [competitor_id]),
        "drawdown": drawdown_chart(season, history, competitor_id, start),
        "holdings": holdings(cash, positions),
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


def _fill_runs(conn, runner, competitor_id):
    """{ledger order id: (run id, seq, schedule)} of the competitor's runs; empty without a runner."""
    runs = {}
    if runner is not None:
        for order_id, run_id, seq, schedule in conn.execute(
                "SELECT o.ledger_order_id, o.run_id, o.seq, r.schedule FROM run_orders o"
                " JOIN runs r ON r.id = o.run_id WHERE r.competitor_id = ? AND o.ledger_order_id IS NOT NULL",
                (competitor_id,)):
            runs[order_id] = (run_id, seq, schedule)
    return runs


def _trades(conn, tables, runner, competitor_id, fills):
    """The fills, newest first, each with its run's schedule and a reason."""
    # Option settlements have no run: their reason is the journal note (`assigned: ...`).
    notes = dict(conn.execute(
        "SELECT f.id, j.note FROM fills f JOIN orders o ON o.id = f.order_id"
        " JOIN cash_journal j ON j.fill_id = f.id"
        " WHERE f.competitor_id = ? AND o.order_key LIKE 'settle:%' AND j.note IS NOT NULL",
        (competitor_id,)).fetchall())
    runs = _fill_runs(conn, runner, competitor_id)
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
            **fill, "symbol": _printable(fill["symbol"]), "gross": metrics.dollars(fill["gross_cents"]),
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

# ---- symbol and trade pages ----


class NotFound(LookupError):
    """The competitor has no such symbol or fill: the page is a 404."""


def _clean(row):
    """A row as a dict, its text made encodable (a lone surrogate is shown escaped)."""
    return {k: _printable(v) if isinstance(v, str) else v for k, v in row.items()}


def _prices(conn, tables, symbol, asset_class):
    """[(at, price)] of the symbol's snapshot market prices (never `average_cost`, which can pool holders)."""
    if not {"valuations", "valuation_prices"} <= tables:
        return []
    return [(datetime.fromisoformat(at), Decimal(price)) for at, price in conn.execute(
        "SELECT v.at, p.price FROM valuation_prices p JOIN valuations v ON v.id = p.valuation_id"
        " WHERE p.symbol = ? AND p.asset_class = ? AND p.source IN ('quote', 'last_good')"
        " AND v.status != 'missed' ORDER BY v.at", (symbol, asset_class))]


def price_chart(symbol, prices, fills):
    """The symbol's snapshot price line with one marker per fill at its fill price, or empty with no price."""
    if not prices:
        return {"empty": True, "series": []}
    markers = [(datetime.fromisoformat(f["filled_at"]), f["price"], f"marker-{f['side']}",
                f"{f['side']} {f['quantity']} at {f['price']} {fmt_time(f['filled_at'])}") for f in fills]
    values = [v for _a, v in prices] + [m[1] for m in markers]
    line = {"key": "price", "label": symbol, "classes": "line-color-0", "market": None, "points": prices}
    low, high = min(values), max(values)
    result = _plot("price", [line], y_axis(low, high), fmt_price, fmt_money_tick, markers)
    result.update(low=low, high=high, low_label=fmt_price(low), high_label=fmt_price(high), markets=[])
    return result


def symbol_page(db_path, season, competitor_id, asset_class, symbol, clock):
    """Everything a symbol page shows. Raises NotFound when the competitor has neither a fill nor a position
    with that symbol and asset class."""
    _board, _history, status, tables, _missed = _read_common(db_path, season, clock)
    led = Ledger(db_path, season, MarketCalendar(), clock)
    try:
        fills = [f for f in led.fills(competitor_id) if f["symbol"] == symbol and f["asset_class"] == asset_class]
        position = next((p for p in led.positions(competitor_id)
                         if p["symbol"] == symbol and p["asset_class"] == asset_class), None)
    finally:
        led.close()
    if not fills and position is None:
        raise NotFound(f"{competitor_id} has no {asset_class} {symbol}")
    runner = _runner(db_path, season, tables, clock)
    with closing(connect(db_path)) as conn:
        trades = _trades(conn, tables, runner, competitor_id, fills[::-1])
        prices = _prices(conn, tables, symbol, asset_class)
    realized = [f["realized_pnl_cents"] for f in fills if f["realized_pnl_cents"] is not None]
    return {
        "status": status, "symbol": _printable(symbol), "asset_class": asset_class, "position": position,
        "counts": {"fills": len(fills), "buys": sum(1 for f in fills if f["side"] == "buy"),
                   "sells": sum(1 for f in fills if f["side"] == "sell"), "closed": len(realized),
                   "wins": sum(1 for c in realized if c > 0)},
        "realized": metrics.dollars(sum(realized)),
        "chart": price_chart(_printable(symbol), prices, fills),
        "trades": trades,
    }


def trade_page(db_path, season, competitor_id, fill_id, clock):
    """Everything a trade page shows: the fill, its reason, its run and the run's model calls.
    Raises NotFound when the fill does not exist or belongs to another competitor."""
    _board, _history, status, tables, _missed = _read_common(db_path, season, clock)
    led = Ledger(db_path, season, MarketCalendar(), clock)
    try:
        fill = next((f for f in led.fills(competitor_id) if f["id"] == fill_id), None)
    finally:
        led.close()
    if fill is None:
        raise NotFound(f"{competitor_id} has no fill {fill_id}")
    runner = _runner(db_path, season, tables, clock)
    page = {"status": status, "run": None, "orders": [], "rejections": [], "calls": []}
    with closing(connect(db_path)) as conn:
        order_key = conn.execute("SELECT order_key FROM orders WHERE id = ?", (fill["order_id"],)).fetchone()[0]
        page["trade"] = _trades(conn, tables, runner, competitor_id, [fill])[0]
        page["settlement"] = order_key.startswith("settle:")
        found = _fill_runs(conn, runner, competitor_id).get(fill["order_id"])
        if found is not None:
            page["run"] = _clean(_dicts(conn, "SELECT * FROM runs WHERE id = ?", (found[0],))[0])
            if "llm_calls" in tables:
                page["calls"] = model_calls(conn, competitor_id, found[0])
    if found is not None:
        page["orders"] = [{**_clean(o), "this": o["ledger_order_id"] == fill["order_id"],
                           "notional": None if o["notional_cents"] is None else metrics.dollars(o["notional_cents"])}
                          for o in runner.run_orders(found[0])]
        page["rejections"] = [_clean(r) for r in runner.run_rejections(found[0])]
    return page


def model_calls(conn, competitor_id, run_id):
    """The run's `llm_calls` rows, oldest first, without prompts; the newest `ok` one is the reason source."""
    calls = [_clean(c) for c in _dicts(
        conn, "SELECT id, created_at, slot, provider, model, used_backup, attempt, outcome, error, input_tokens,"
        " output_tokens, latency_ms, cost_usd, reply FROM llm_calls WHERE competitor_id = ? AND run_id = ?"
        " ORDER BY id", (competitor_id, str(run_id)))]
    source = max((c["id"] for c in calls if c["outcome"] == "ok"), default=None)
    for c in calls:
        c["cost_usd"] = None if c["cost_usd"] is None else Decimal(c["cost_usd"])
        c["reason_source"] = c["id"] == source
    return calls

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

# ---- charts ----


WIDTH, HEIGHT, PAD = 800, 300, 10
COLOURS = 5  # line-color-0..4 in base.css
DASHES = 3  # line-dash-0..2 in base.css
PLACES = Decimal("0.01")
X_TICKS = 6
SPARK_W, SPARK_H, SPARK_PAD = 80, 24, 3


def _coord(value):
    return str(value.quantize(PLACES, ROUND_HALF_UP))


def _share(part, whole):
    """`part` as a percentage of `whole`, 2 places (coordinates and widths in %)."""
    return _coord(Decimal(part) * 100 / whole)


def _align(left):
    """Where a label sits on its position, so labels at the edges stay inside the box."""
    left = Decimal(left)
    return "start" if left < 15 else "end" if left > 85 else "middle"


def nice_step(span):
    """The smallest step of 1, 2 or 5 times a power of ten that is at least `span / 4` (span > 0)."""
    target = Decimal(span) / 4
    power = Decimal(1).scaleb(target.adjusted())  # 10^k <= target < 10^(k+1)
    return next(m * power for m in (1, 2, 5, 10) if m * power >= target)


def _ticks(bottom, top, step):
    ticks, value = [], bottom
    while value <= top:
        ticks.append(value)
        value += step
    return ticks


def y_axis(low, high):
    """(bottom, top, ticks) of a value axis: equal steps of `nice_step`, every value inside.

    When `low == high` the axis first widens by `max(|low| / 100, 1)` on each side.
    """
    if low == high:
        d = max(abs(low) / 100, Decimal(1))
        low, high = low - d, high + d
    step = nice_step(high - low)
    bottom = (low / step).to_integral_value(ROUND_FLOOR) * step
    top = (high / step).to_integral_value(ROUND_CEILING) * step
    return bottom, top, _ticks(bottom, top, step)


def drawdown_axis(deepest):
    """(bottom, top, ticks) of a drawdown axis in negative %: 0 at the top, down to the nice ceiling of
    the deepest drawdown (`0%` to `1%` when it never falls)."""
    deepest = deepest or Decimal(1)
    step = nice_step(deepest)
    floor = (deepest / step).to_integral_value(ROUND_CEILING) * step
    return -floor, Decimal(0), [-t for t in reversed(_ticks(Decimal(0), floor, step))]


def x_ticks(first, last):
    """At most 6 times evenly spaced from `first` to `last`, as [(time, New York date)], repeated dates dropped."""
    times = [first] if first == last else [first + (last - first) * i / (X_TICKS - 1) for i in range(X_TICKS)]
    ticks, seen = [], set()
    for at in times:
        label = f"{at.astimezone(NEW_YORK):%Y-%m-%d}"
        if label not in seen:
            seen.add(label)
            ticks.append((at, label))
    return ticks


def drawdowns(start, values):
    """The drawdown % at each value from the running peak over `start` then the values, as metrics.max_drawdown."""
    peak, result = start, []
    for value in values:
        peak = max(peak, value)
        result.append(Decimal(peak - value) / peak * 100)
    return result


def _plot(chart_id, lines, axis, fmt, tick_fmt, markers=()):
    """An SVG line chart with axes and hover data, every coordinate a Decimal written with 2 places.

    `lines`: [{"key", "label", "classes", "market", "points": [(at, value)]}]; `axis`: (bottom, top, ticks);
    `fmt` formats a value for the tooltip, `tick_fmt(tick, step)` a tick; `markers`: [(at, value, classes, title)].
    Needs at least one point.
    """
    times = sorted({at for line in lines for at, _v in line["points"]})
    every = times + [m[0] for m in markers]
    first, last = min(every), max(every)
    span = (last - first) // ONE_MICROSECOND
    bottom, top, ticks = axis
    width, height = Decimal(WIDTH - 2 * PAD), Decimal(HEIGHT - 2 * PAD)

    def x(at):
        return PAD + Decimal((at - first) // ONE_MICROSECOND) * width / span if span else Decimal(WIDTH) / 2

    def y(value):
        return HEIGHT - PAD - (value - bottom) * height / (top - bottom)

    series, hover = [], []
    for line in lines:
        dom_id = f"series-{line['key']}" if chart_id == "value" else f"{chart_id}-series-{line['key']}"
        coords = [(_coord(x(at)), _coord(y(value))) for at, value in line["points"]]
        series.append({
            "key": line["key"], "id": dom_id, "label": line["label"], "classes": line["classes"],
            "market": line.get("market"),
            "points": " ".join(f"{a},{b}" for a, b in coords) if len(coords) >= 2 else None,
            "dot": coords[0] if len(coords) == 1 else None,
        })
        values = dict(line["points"])
        hover.append({"id": dom_id, "label": line["label"], "market": line.get("market"),
                      "values": [fmt(values[at]) if at in values else NONE for at in times]})
    x_marks = []
    for n, (at, label) in enumerate(x_ticks(first, last)):
        left = _share(x(at), WIDTH)
        x_marks.append({"x": _coord(x(at)), "left": left, "label": label, "align": _align(left), "minor": n % 2 == 1})
    return {
        "empty": False, "id": chart_id, "width": WIDTH, "height": HEIGHT, "series": series,
        "y_ticks": [{"y": _coord(y(t)), "top": _share(y(t), HEIGHT), "label": tick_fmt(t, ticks[1] - ticks[0])}
                    for t in ticks],
        "x_ticks": x_marks,
        "markers": [{"cx": _coord(x(at)), "cy": _coord(y(value)), "classes": classes, "title": title}
                    for at, value, classes, title in markers],
        "hover": {"width": WIDTH, "times": [{"x": _coord(x(at)), "left": _share(x(at), WIDTH), "label": fmt_time(at)}
                                            for at in times], "lines": hover},
        "first": f"{first.astimezone(NEW_YORK):%Y-%m-%d}", "last": f"{last.astimezone(NEW_YORK):%Y-%m-%d}",
    }


def _tick_pct(value, _step):
    """A drawdown tick: `0%`, `2.5%` (the depth, unsigned, exact)."""
    return f"{abs(value).normalize():f}%"


def _lines(season, history, competitor_ids):
    """The benchmark and the given competitors' value lines, in season order."""
    names = {c.id: f"{c.name} ({c.market})" for c in season.competitors}  # names repeat across markets
    competitors = {c.id: (i, c) for i, c in enumerate(season.competitors)}
    lines = [{"key": "benchmark", "label": "S&P 500 (SPY)", "classes": "line-benchmark", "market": None,
              "points": list(history["benchmark"])}]
    for cid in competitor_ids:
        i, c = competitors[cid]
        lines.append({"key": cid, "label": names[cid], "market": c.market,
                      "classes": f"line-color-{i % COLOURS} line-dash-{i // COLOURS % DASHES}",
                      "points": [(at, value) for at, value, _stale in history["competitors"][cid]]})
    return lines


def chart(season, history, competitor_ids, markets=False):
    """The value chart of the benchmark and the given competitors (Decimal only).

    With `markets`, one filter per market of the season, in season order of first appearance.
    """
    lines = _lines(season, history, competitor_ids)
    values = [v for line in lines for _a, v in line["points"]]
    if not values:
        return {"empty": True, "series": []}
    low, high = min(values), max(values)
    result = _plot("value", lines, y_axis(low, high), fmt_money, fmt_money_tick)
    result.update(low=low, high=high, low_label=fmt_money(low), high_label=fmt_money(high),
                  markets=list(dict.fromkeys(c.market for c in season.competitors)) if markets else [])
    return result


def drawdown_chart(season, history, competitor_id, start):
    """The underwater chart of a competitor (from `start`, its starting cash) and the benchmark."""
    lines = _lines(season, history, [competitor_id])
    lines[0]["points"] = list(zip((at for at, _v in lines[0]["points"]),
                                  drawdowns(season.starting_cash, [v for _a, v in lines[0]["points"]]), strict=True))
    lines[1]["points"] = list(zip((at for at, _v in lines[1]["points"]),
                                  drawdowns(start, [v for _a, v in lines[1]["points"]]), strict=True))
    depths = {line["key"]: max((v for _a, v in line["points"]), default=None) for line in lines}
    if all(d is None for d in depths.values()):
        return {"empty": True, "series": []}
    for line in lines:
        line["points"] = [(at, -v) for at, v in line["points"]]
    deepest = max(d for d in depths.values() if d is not None)
    result = _plot("drawdown", lines, drawdown_axis(deepest), lambda v: fmt_pct(-v), _tick_pct)
    result.update(depths=depths, markets=[])
    return result


def sparkline(points):
    """A small line of [(at, value)] scaled to its own low and high: {"points"} or {"dot"}, None with no point."""
    if not points:
        return None
    w, h, pad = Decimal(SPARK_W), Decimal(SPARK_H), Decimal(SPARK_PAD)
    if len(points) == 1:
        return {"points": None, "dot": (_coord(w / 2), _coord(h / 2))}
    first, last = points[0][0], points[-1][0]
    span = (last - first) // ONE_MICROSECOND
    low, high = min(v for _a, v in points), max(v for _a, v in points)
    coords = []
    for at, value in points:
        x = pad + Decimal((at - first) // ONE_MICROSECOND) * (w - 2 * pad) / span if span else w / 2
        y = h - pad - (value - low) * (h - 2 * pad) / (high - low) if high != low else h / 2
        coords.append(f"{_coord(x)},{_coord(y)}")
    return {"points": " ".join(coords), "dot": None}


def _sign(value):
    return "flat" if value is None or value == 0 else "up" if value > 0 else "down"


def return_bars(rows, benchmark):
    """One bar per competitor from 0 to its return, on a scale from min(0, returns, S&P 500) to the max."""
    bench = benchmark["return_pct"]
    values = [Decimal(0)] + [r["return_pct"] for r in rows] + ([] if bench is None else [bench])
    low, high = min(values), max(values)

    def pos(value):
        return (value - low) * 100 / (high - low) if high != low else Decimal(0)

    zero = pos(Decimal(0))
    bars = []
    for r in rows:
        at = pos(r["return_pct"])
        bars.append({"competitor_id": r["competitor_id"], "name": r["name"], "market": r["market"],
                     "return_pct": r["return_pct"], "sign": _sign(r["return_pct"]),
                     "left": _coord(min(zero, at)), "width": _coord(abs(at - zero))})
    marker = None if bench is None else _coord(pos(bench))
    return {"zero": _coord(zero), "benchmark": bench, "marker": marker,
            "marker_align": None if marker is None else _align(marker), "bars": bars}


def summary(rows, benchmark, as_of):
    """The leaderboard's summary cards."""
    bench = benchmark["return_pct"]
    return {
        "leader": rows[0] if as_of is not None and rows else None,
        "benchmark": bench,
        "beating": None if bench is None else sum(
            1 for r in rows if r["vs_benchmark_pct"] is not None and r["vs_benchmark_pct"] > 0),
        "competitors": len(rows),
        "cost": sum((r["ai_cost_usd"] for r in rows), Decimal(0)),
        "unpriced": sum(r["unpriced_calls"] for r in rows),
    }


def holdings(cash, positions):
    """The book at cost: bars for each long position (cost basis descending) then cash, with their share
    of the total rounded half up to 0.01; short positions listed apart with the premium received."""
    longs = sorted((p for p in positions if p["quantity"] > 0), key=lambda p: p["cost_basis"], reverse=True)
    shorts = [{"symbol": _printable(p["symbol"]), "asset_class": p["asset_class"], "premium": -p["cost_basis"]}
              for p in positions if p["quantity"] < 0]
    total = cash + sum((p["cost_basis"] for p in longs), Decimal(0))
    bars = []
    if total != 0:
        items = [(_printable(p["symbol"]), p["asset_class"], p["cost_basis"]) for p in longs] + [(None, None, cash)]
        for symbol, asset_class, amount in items:
            share = (amount * 100 / total).quantize(CENT, ROUND_HALF_UP)
            bars.append({"symbol": symbol, "asset_class": asset_class, "amount": amount, "share": share,
                         "width": _coord(share)})
    return {"total": total, "bars": bars, "shorts": shorts}
