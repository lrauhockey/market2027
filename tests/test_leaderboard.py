import dataclasses
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path

import pytest

from app import create_app
from blueprints.leaderboard import service
from engine import metrics
from engine.ledger import Ledger
from engine.schedule import weekly
from engine.season import init_season, load_season, season_toml
from engine.valuation import Valuer
from llm.usage import UsageStore
from marketdata.calendar import NEW_YORK, MarketCalendar
from scripts import seed_sample
from scripts.seed_sample import SampleMarket, seed
from tests.runner_fakes import (
    ROOT,
    SEASON,
    FakeClock,
    FakeStrategy,
    FreshQuotes,
    make_runner,
)

FIXED_NOW = datetime(2026, 11, 28, 17, 0, tzinfo=UTC)  # a Saturday, 12:00 New York
NEXT_SLOT = datetime(2026, 11, 28, 16, 0, tzinfo=NEW_YORK)  # the next scheduled snapshot
IDS = [c.id for c in SEASON.competitors]


# ---- helpers ----

class Page(HTMLParser):
    """Collects data-col cells by row, rows in order, tables and whether each sits where it must."""

    def __init__(self, html):
        super().__init__()
        self.stack = []  # (tag, classes, attrs)
        self.rows = []  # (row key, {col: text})
        self.cells = []  # [col, text parts, in mono]
        self.open = []  # cells being read
        self.tables_wrapped = []
        self.fills = 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "table":
            self.tables_wrapped.append(any("table-wrap" in c for _t, c, _a in self.stack))
        if tag == "tr":
            key = attrs.get("data-competitor") or attrs.get("data-row") or attrs.get("data-position")
            if "data-fill" in attrs:
                self.fills += 1
            self.rows.append((key, {}))
        self.stack.append((tag, classes, attrs))
        if "data-col" in attrs:
            mono = any("mono" in c for _t, c, _a in self.stack)
            cell = [attrs["data-col"], [], mono, len(self.stack)]
            self.open.append(cell)
            self.cells.append(cell)

    def handle_endtag(self, tag):
        while self.stack:
            if self.open and self.open[-1][3] == len(self.stack):
                cell = self.open.pop()
                if self.rows:
                    self.rows[-1][1][cell[0]] = "".join(cell[1]).strip()
            if self.stack.pop()[0] == tag:
                break

    def handle_data(self, data):
        for cell in self.open:
            cell[1].append(data)

    def row(self, key):
        return next(cols for k, cols in self.rows if k == key)

    def col(self, name):
        """The first cell named `name` anywhere on the page."""
        return next("".join(c[1]).strip() for c in self.cells if c[0] == name)


def seeded(tmp_path, name="s"):
    season_file, db = seed(tmp_path / name, FIXED_NOW)
    return season_file, db, load_season(season_file)


def client(db, season_file, now=FIXED_NOW):
    return create_app(lambda: now, db_path=db, season_file=season_file).test_client()


def html(c, url, status=200):
    response = c.get(url)
    assert response.status_code == status, response.get_data(as_text=True)
    return response.get_data(as_text=True)


def strip(page):
    """The text of the page's one header strip, tags removed and spaces collapsed."""
    assert page.count('class="card strip"') == 1 and not re.search(r'class="card (season|status)"', page)
    section = re.search(r'<section class="card strip" aria-label="Season and status">.*?</section>', page, re.DOTALL)
    return " ".join(re.sub(r"<[^>]+>", "", section.group(0)).split())


def snapshot_of(db):
    conn = sqlite3.connect(db)
    try:
        schema = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
        counts = {name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                  for (kind, name, _sql) in schema if kind == "table"}
        return schema, counts
    finally:
        conn.close()


def execute(db, sql, params=()):
    conn = sqlite3.connect(db)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def all_urls(season, db=None):
    """Every page: the leaderboard, each competitor and, with `db`, each symbol and trade page of its fills."""
    urls = ["/"] + [f"/competitor/{c.id}" for c in season.competitors]
    if db is not None:
        conn = sqlite3.connect(db)
        try:
            symbols = conn.execute("SELECT DISTINCT competitor_id, asset_class, symbol FROM fills"
                                   " UNION SELECT competitor_id, asset_class, symbol FROM positions").fetchall()
            fills = conn.execute("SELECT competitor_id, id FROM fills").fetchall()
        finally:
            conn.close()
        urls += [f"/competitor/{cid}/symbol/{ac}/{symbol}" for cid, ac, symbol in sorted(symbols)]
        urls += [f"/competitor/{cid}/trade/{fid}" for cid, fid in fills]
    return urls


# ---- formatters (AC 2) ----

def test_money():
    assert service.fmt_money(Decimal("1234.56")) == "$1,234.56"
    assert service.fmt_money(Decimal("-1234.56")) == "-$1,234.56"
    assert service.fmt_money(Decimal(0)) == "$0.00"
    assert service.fmt_money(Decimal("1234567.89")) == "$1,234,567.89"
    assert service.fmt_money(Decimal("0.005")) == "$0.01"
    assert service.fmt_money(Decimal("-0.004")) == "$0.00"
    assert service.fmt_money(None) == "—"


def test_percentages():
    assert service.fmt_signed_pct(Decimal("1.23")) == "+1.23%"
    assert service.fmt_signed_pct(Decimal("-0.50")) == "-0.50%"
    assert service.fmt_signed_pct(Decimal("0.00")) == "0.00%"
    assert service.fmt_signed_pct(Decimal("1234.5")) == "+1234.50%"
    assert service.fmt_signed_pct(None) == "—"
    assert service.fmt_pct(Decimal("3.21")) == "3.21%"
    assert service.fmt_pct(Decimal(0)) == "0.00%"
    assert service.fmt_pct(Decimal(100)) == "100.00%"
    assert service.fmt_pct(None) == "—"


def test_integers_costs_decimals_and_times():
    assert service.fmt_int(0) == "0"
    assert service.fmt_int(1234567) == "1,234,567"
    assert service.fmt_int(-1234) == "-1,234"
    assert service.fmt_int(None) == "—"
    assert service.fmt_cost(Decimal("0.00005")) == "$0.0001"
    assert service.fmt_cost(Decimal("0.01234")) == "$0.0123"
    assert service.fmt_cost(Decimal(0)) == "$0.0000"
    assert service.fmt_cost(Decimal("1234.5")) == "$1,234.5000"
    assert service.fmt_cost(None) == "—"
    assert service.fmt_decimal(Decimal("0.12345678")) == "0.12345678"
    assert service.fmt_decimal(Decimal("100.650300")) == "100.650300"
    assert service.fmt_decimal(None) == "—"
    assert service.fmt_time(datetime(2027, 1, 4, 21, 0, tzinfo=UTC)) == "2027-01-04 16:00 ET"
    assert service.fmt_time("2027-07-01T20:00:00+00:00") == "2027-07-01 16:00 ET"
    assert service.fmt_time(None) == "—"


def test_formatters_never_use_float():
    found = subprocess.run(["grep", "-n", "float", "blueprints/leaderboard/service.py"],
                           check=False, cwd=ROOT, capture_output=True, text=True)
    assert found.stdout == ""


# ---- numbers match the service (AC 1, AC 10) ----

def test_leaderboard_rows_match_the_service(tmp_path):
    season_file, db, season = seeded(tmp_path)
    page = Page(html(client(db, season_file), "/"))
    board = metrics.leaderboard(db, season)
    keys = [k for k, _cols in page.rows if k is not None]
    assert keys == ["benchmark"] + [r["competitor_id"] for r in board["competitors"]]
    assert keys[1:] != IDS  # the seed's returns reorder them, so the order really comes from metrics
    missed = {"ai-nemotron-stocks": 1}
    for rank, r in enumerate(board["competitors"], 1):
        cols = page.row(r["competitor_id"])
        assert cols == {
            "rank": str(rank),
            "value": service.fmt_money(r["value"]),
            "return": service.fmt_signed_pct(r["return_pct"]),
            "vs": service.fmt_signed_pct(r["vs_benchmark_pct"]),
            "drawdown": service.fmt_pct(r["max_drawdown_pct"]),
            "closed": service.fmt_int(r["closed_trades"]),
            "win_rate": service.fmt_pct(r["win_rate_pct"]),
            "wins": f"{r['wins']} / {r['closed_trades']}",
            "days": service.fmt_int(r["days_in_market"]),
            "input_tokens": service.fmt_int(r["input_tokens"]),
            "output_tokens": service.fmt_int(r["output_tokens"]),
            "cost": service.fmt_cost(r["ai_cost_usd"]),
            "missed": str(missed.get(r["competitor_id"], 0)),
            **({"unpriced": f"({r['unpriced_calls']} unpriced)"} if r["unpriced_calls"] else {}),
        }
    b = board["benchmark"]
    assert page.row("benchmark") == {"value": service.fmt_money(b["value"]),
                                     "return": service.fmt_signed_pct(b["return_pct"]),
                                     "drawdown": service.fmt_pct(b["max_drawdown_pct"])}
    assert b["value"] is not None
    assert all(mono for _col, _text, mono, _depth in page.cells)
    assert page.tables_wrapped == [True]


def test_competitor_pages_match_the_service_and_the_ledger(tmp_path):
    season_file, db, season = seeded(tmp_path)
    c = client(db, season_file)
    board = {r["competitor_id"]: r for r in metrics.leaderboard(db, season)["competitors"]}
    led = Ledger(db, season, MarketCalendar(), lambda: FIXED_NOW)
    try:
        for cid in IDS:
            page = Page(html(c, f"/competitor/{cid}"))
            r = board[cid]
            assert page.col("value") == service.fmt_money(r["value"])
            assert page.col("return") == service.fmt_signed_pct(r["return_pct"])
            assert page.col("vs") == service.fmt_signed_pct(r["vs_benchmark_pct"])
            assert page.col("drawdown") == service.fmt_pct(r["max_drawdown_pct"])
            assert page.col("closed") == service.fmt_int(r["closed_trades"])
            assert page.col("win_rate") == service.fmt_pct(r["win_rate_pct"])
            assert page.col("days") == service.fmt_int(r["days_in_market"])
            assert page.col("cost") == service.fmt_cost(r["ai_cost_usd"])
            assert page.col("input_tokens") == service.fmt_int(r["input_tokens"])
            assert page.col("cash") == service.fmt_money(led.cash(cid))
            positions = led.positions(cid)
            shown = {k: cols for k, cols in page.rows if cols and "quantity" in cols}
            assert shown == {p["symbol"]: {"quantity": str(p["quantity"]),
                                           "average_cost": service.fmt_money(p["average_cost"]),
                                           "cost_basis": service.fmt_money(p["cost_basis"])} for p in positions}
            assert page.fills == len(led.fills(cid))
            assert all(mono for _col, _text, mono, _depth in page.cells if _col != "reason")
            assert all(page.tables_wrapped)
    finally:
        led.close()


# ---- empty season (AC 3) ----

def test_empty_season_pages(tmp_path):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "season.db"
    init_season(db, SEASON)
    before = snapshot_of(db)
    c = client(db, ROOT / "config" / "season.toml", datetime(2027, 2, 1, tzinfo=UTC))
    page = html(c, "/")
    rows = Page(page)
    assert [k for k, _c in rows.rows if k] == ["benchmark"] + IDS
    for cid in IDS:
        assert rows.row(cid)["value"] == "$100,000.00" and rows.row(cid)["return"] in ("+0.00%", "0.00%")
    assert rows.row("benchmark")["value"] == "not started"
    assert "No snapshots yet" in page and "No snapshot yet" in page and "No run yet" in page
    for cid in IDS:
        text = html(c, f"/competitor/{cid}")
        for expected in ("No positions", "No trades", "No runs yet", "No snapshots yet"):
            assert expected in text
        assert ("No scan yet" in text) == (cid == "oversold")
    assert snapshot_of(db) == before
    assert {p.name for p in db.parent.iterdir()} <= {"season.db", "season.db-wal", "season.db-shm"}


def test_pre_season(tmp_path):
    db = tmp_path / "season.db"
    init_season(db, SEASON)
    page = html(client(db, ROOT / "config" / "season.toml", datetime(2026, 12, 1, tzinfo=UTC)), "/")
    assert '<span class="badge badge-warning">Pre-season</span>' in page
    assert "Running" not in strip(page) and "Overdue" not in page


def test_no_database_and_no_season_file(tmp_path):
    db = tmp_path / "missing.db"
    c = client(db, ROOT / "config" / "season.toml")
    for url in ("/", "/competitor/oversold"):
        page = html(c, url)
        assert strip(page) == ("Season 2027 Pre-season 2027-01-04 09:30 – 2027-12-31 16:00 ET"
                               " No season database yet: run venv/bin/python scripts/season.py init")
        assert '<span class="mono nowrap">venv/bin/python scripts/season.py init</span>' in page
    page = html(client(db, tmp_path / "none.toml"), "/")
    assert "is not initialised." in page
    assert list(tmp_path.iterdir()) == []


# ---- read-only (AC 4) ----

def test_pages_change_nothing(tmp_path):
    season_file, db, season = seeded(tmp_path)
    before = snapshot_of(db)
    files = sorted(p.name for p in db.parent.iterdir())
    c = client(db, season_file)
    urls = all_urls(season, db)
    assert any("/symbol/crypto/BTC/USD" in u for u in urls) and any("/trade/" in u for u in urls)
    for url in urls:
        html(c, url)
    for url in ("/", "/competitor/oversold", "/competitor/oversold/symbol/stock/PFE", "/competitor/oversold/trade/1"):
        for method in (c.post, c.put, c.delete, c.patch):
            assert method(url).status_code == 405
    assert snapshot_of(db) == before
    assert sorted(p.name for p in db.parent.iterdir() if not p.name.endswith(("-wal", "-shm"))) == [
        f for f in files if not f.endswith(("-wal", "-shm"))]


def test_every_route_is_get_only():
    rules = list(create_app().url_map.iter_rules())
    assert {r.rule for r in rules} == {
        "/", "/competitor/<competitor_id>", "/competitor/<competitor_id>/symbol/<asset_class>/<path:symbol>",
        "/competitor/<competitor_id>/trade/<int:fill_id>", "/status", "/static/<path:filename>"}
    for rule in rules:
        assert rule.methods <= {"GET", "HEAD", "OPTIONS"}, rule


def test_service_never_writes_or_loads_a_season_file():
    found = subprocess.run(
        ["grep", "-rnE", r"submit\(|apply_split|run_slot|run_now|snapshot_slot|snapshot_now|\.record\(",
         "blueprints/"], check=False, cwd=ROOT, capture_output=True, text=True)
    assert found.stdout == ""
    found = subprocess.run(["grep", "-rnE", "--include=*.py", r"load_season|season(-dev)?\.toml",
                            "blueprints/leaderboard/service.py"], check=False, cwd=ROOT, capture_output=True, text=True)
    assert found.stdout == ""


def test_runner_tables_missing_show_no_runs(tmp_path):
    db = tmp_path / "season.db"
    init_season(db, SEASON)
    UsageStore(db, lambda: FIXED_NOW).close()  # llm_calls only: still no runner tables
    before = snapshot_of(db)
    page = html(client(db, ROOT / "config" / "season.toml", datetime(2027, 2, 1, tzinfo=UTC)),
                "/competitor/oversold")
    assert "No runs yet" in page and "No scan yet" in page
    assert snapshot_of(db) == before


# ---- read errors and unknown ids (AC 8) ----

def test_unknown_competitor_is_404(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    page = html(client(db, season_file), "/competitor/nope", 404)
    assert "Traceback" not in page


def test_mismatched_season_and_database_is_500(tmp_path):
    _season_file, db, _season = seeded(tmp_path)
    c = client(db, ROOT / "config" / "season.toml")
    for url in ("/", "/competitor/oversold"):
        page = html(c, url, 500)
        assert '<p class="error-line">error: database' in page and "Traceback" not in page


def test_schema_version_mismatch_is_500(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    execute(db, "PRAGMA user_version = 99")
    page = html(client(db, season_file), "/competitor/oversold", 500)
    assert "error: database schema version is 99" in page


def test_a_failing_database_is_500(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    execute(db, "DROP TABLE fills")
    page = html(client(db, season_file), "/", 500)
    assert "error: " in page and "Traceback" not in page


# ---- header strip (AC 5) ----

def test_a_stale_snapshot_and_a_stale_competitor(tmp_path):
    season_file, db, season = seeded(tmp_path)
    clock = FakeClock(NEXT_SLOT)
    market = SampleMarket(season.start.astimezone(NEW_YORK).date(), clock)
    market.missing.add((NEXT_SLOT.astimezone(UTC), "AAPL"))
    assert Valuer(db, season, market, clock).snapshot_slot(NEXT_SLOT).status == "stale"
    c = client(db, season_file, NEXT_SLOT + timedelta(minutes=5))
    page = html(c, "/")
    assert '<span class="nowrap"><span class="badge badge-warning">Stale</span> carried-over prices</span>' in page
    assert "Stale carried-over prices" in strip(page)
    row = re.search(r'<tr data-competitor="ai-claude-stocks">.*?</tr>', page, re.DOTALL).group(0)
    assert '<span class="badge badge-warning">stale</span>' in row
    other = re.search(r'<tr data-competitor="oversold">.*?</tr>', page, re.DOTALL).group(0)
    assert "stale</span>" not in other
    assert '<span class="badge badge-warning">stale</span>' in html(c, "/competitor/ai-claude-stocks")


def test_the_seeded_newest_snapshot_is_not_stale(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    page = html(client(db, season_file), "/")
    assert "carried-over" not in page and "Stale" not in strip(page)
    assert '<span class="label">Last snapshot</span> <span class="mono">2026-11-27 16:00 ET</span>' in page


def test_an_overdue_snapshot(tmp_path):
    season_file, db, season = seeded(tmp_path)
    line = ('<span class="badge badge-danger">Overdue</span> No snapshot recorded for'
            ' <span class="mono nowrap">2026-11-28 16:00 ET</span>: the worker may be stopped')
    assert line in html(client(db, season_file, NEXT_SLOT + timedelta(minutes=15)), "/")
    assert "Overdue" not in html(client(db, season_file, NEXT_SLOT + timedelta(minutes=14, seconds=59)), "/")
    assert line in html(client(db, season_file, NEXT_SLOT + timedelta(minutes=15)), "/competitor/wheel")
    clock = FakeClock(NEXT_SLOT)
    Valuer(db, season, SampleMarket(season.start.astimezone(NEW_YORK).date(), clock), clock).snapshot_slot(NEXT_SLOT)
    assert "Overdue" not in html(client(db, season_file, NEXT_SLOT + timedelta(minutes=30)), "/")


def test_status_in_the_repeated_fall_back_hour(tmp_path):
    # 2026-11-01 01:30 New York happens twice: each must read like the same instant given in UTC.
    _season_file, db, season = seeded(tmp_path)
    for fold in (0, 1):
        local = datetime(2026, 11, 1, 1, 30, fold=fold, tzinfo=NEW_YORK)
        assert (service.leaderboard_page(db, season, lambda local=local: local)["status"]
                == service.leaderboard_page(db, season, lambda local=local: local.astimezone(UTC))["status"])
        assert service.season_state(season, local) == service.season_state(season, local.astimezone(UTC))
    start = season.start.astimezone(UTC)
    assert service.season_state(season, start - timedelta(microseconds=1)) == "pre"
    assert service.season_state(season, start) == "running"
    assert service.season_state(season, season.end.astimezone(UTC)) == "ended"


def test_missed_counts(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    c = client(db, season_file)
    page = html(c, "/")
    assert '<span class="label">Missed snapshots</span> <span class="badge badge-warning mono">1</span>' in page
    assert '<span class="label">Missed runs</span> <span class="badge badge-warning mono">1</span>' in page
    assert "Missed snapshots 1 Missed runs 1" in strip(page) and "2026-11-02 16:00 ET" not in strip(page)
    assert Page(page).row("ai-nemotron-stocks")["missed"] == "1"
    competitor = html(c, "/competitor/ai-nemotron-stocks")
    assert '<span class="badge badge-warning">missed</span>' in competitor
    assert "RuntimeError: sample: the model reply could not be read twice" in competitor


def test_season_has_ended(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    page = html(client(db, season_file, datetime(2028, 1, 1, tzinfo=UTC)), "/")
    assert '<span class="badge badge-muted">Ended</span>' in page and "Running" not in strip(page)


def test_test_season_shows_test_run(tmp_path):
    season = dataclasses.replace(SEASON, name="test", start=datetime(2026, 12, 1, 9, 7, tzinfo=NEW_YORK),
                                 end=SEASON.start)
    season_file = tmp_path / "season-test.toml"
    season_file.write_text(season_toml(season))
    db = tmp_path / "test.db"
    init_season(db, season)
    page = html(client(db, season_file, datetime(2026, 12, 2, tzinfo=UTC)), "/")
    assert strip(page).startswith("Season test Test run Running 2026-12-01 09:07 – 2027-01-04 09:30 ET")
    assert '<span class="label">Season</span> test <span class="badge badge-info">Test run</span>' in page
    sample_file, sample_db, _season = seeded(tmp_path)
    assert "Test run" not in html(client(sample_db, sample_file), "/")


def test_every_contest_page_has_one_strip_with_every_status_item(tmp_path):
    season_file, db, season = seeded(tmp_path)
    c = client(db, season_file)
    dates = f"{season.start.strftime('%Y-%m-%d %H:%M')} – {season.end.strftime('%Y-%m-%d %H:%M')} ET"
    urls = all_urls(season, db)
    assert any("/symbol/" in u for u in urls) and any("/trade/" in u for u in urls)
    for url in urls:
        text = strip(html(c, url))
        assert text.startswith(f"Season sample Running {dates} Last snapshot 2026-11-27 16:00 ET Last run "), url
        assert text.endswith(" ET Missed snapshots 1 Missed runs 1") and "No season database" not in text, url


def test_strip_state_badge_before_during_and_after_the_season(tmp_path):
    season_file, db, season = seeded(tmp_path)
    start, end = season.start.astimezone(UTC), season.end.astimezone(UTC)
    for now, tone, state in ((start - timedelta(microseconds=1), "warning", "Pre-season"),
                             (start, "success", "Running"), (end, "muted", "Ended")):
        for url in ("/", "/competitor/oversold"):
            page = html(client(db, season_file, now), url)
            assert f'<span class="badge badge-{tone}">{state}</span>' in page
            assert [s for s in ("Pre-season", "Running", "Ended") if s in strip(page)] == [state]


def test_strip_with_no_snapshot_and_no_run_shows_zero_missed(tmp_path):
    db = tmp_path / "season.db"
    init_season(db, SEASON)
    page = html(client(db, ROOT / "config" / "season.toml", datetime(2027, 1, 4, 14, 40, tzinfo=UTC)), "/")
    assert strip(page) == ("Season 2027 Running 2027-01-04 09:30 – 2027-12-31 16:00 ET No snapshot yet No run yet"
                           " Missed snapshots 0 Missed runs 0")
    assert '<span class="label">Missed snapshots</span> <span class="mono">0</span>' in page
    assert '<span class="label">Missed runs</span> <span class="mono">0</span>' in page


def test_strip_escapes_the_season_name(tmp_path):
    season_file = tmp_path / "season.toml"
    season_file.write_text(season_toml(dataclasses.replace(SEASON, name="<b>x</b>")))
    page = html(client(tmp_path / "none.db", season_file, datetime(2026, 12, 1, tzinfo=UTC)), "/")
    assert '<span class="label">Season</span> &lt;b&gt;x&lt;/b&gt;' in page and "<b>x</b>" not in page


def test_dry_run_badge(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    page = html(client(db, season_file), "/competitor/ai-claude-stocks")
    assert '<span class="badge badge-info">dry run</span>' in page
    assert "<td class=\"mono\">manual</td>" in page


# ---- trade reasons (AC 6) ----

def reasons(c, cid):
    page = Page(html(c, f"/competitor/{cid}"))
    return [cols["reason"] for _k, cols in page.rows if "reason" in cols]


def test_trade_reasons(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    c = client(db, season_file)
    assert reasons(c, "ai-claude-stocks") == [
        "Take half the gain after a strong run.", "The cloud thesis broke: cut the loss.",
        "Cloud growth should re-accelerate this quarter.",
        "Services revenue keeps compounding and the pullback looks done."]
    assert "Momentum is building after the halving drift." in reasons(c, "ai-claude-crypto")
    assert reasons(c, "trailing-stop") == ["stop_loss", "Pricing power and a calm chart.",
                                           "A defensive name sitting on long-term support."]
    assert reasons(c, "oversold") == ["stop loss", "exit: recovered", "oversold scan: rank 1, Williams %R -93.1",
                                      "oversold scan: rank 2, Williams %R -91.2",
                                      "oversold scan: rank 1, Williams %R -96.5"]


def test_realized_pnl_colours(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    page = html(client(db, season_file), "/competitor/oversold")
    assert '<td class="mono num positive">$1,' in page and '<td class="mono num negative">-$' in page


def claude_runs(db):
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT run_id FROM llm_calls WHERE competitor_id = 'ai-claude-stocks' AND outcome = 'ok'")]
    finally:
        conn.close()


def test_model_text_is_escaped(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    reply = json.dumps({"trades": [{"symbol": "AAPL", "action": "buy", "reason": "<script>alert(1)</script>"},
                                   {"symbol": "MSFT", "action": "buy", "reason": "<b>bold</b>"}]})
    execute(db, "UPDATE llm_calls SET reply = ? WHERE competitor_id = 'ai-claude-stocks'", (reply,))
    page = html(client(db, season_file), "/competitor/ai-claude-stocks")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page and "<script>alert" not in page
    assert "&lt;b&gt;bold&lt;/b&gt;" in page


def test_another_competitors_call_with_the_same_run_id_is_not_used(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    run_id = claude_runs(db)[0]
    store = UsageStore(db, lambda: FIXED_NOW)
    try:
        store.record(competitor_id="ai-openai-stocks", run_id=run_id, slot="openai", provider="openai",
                     model="m", used_backup=False, attempt=1, outcome="ok", error=None, input_tokens=1,
                     output_tokens=1, latency_ms=1, cost_usd=None, system_prompt="s", prompt="p",
                     reply=json.dumps({"trades": [{"symbol": "AAPL", "action": "buy", "reason": "WRONG"},
                                                  {"symbol": "MSFT", "action": "buy", "reason": "WRONG"}]}))
    finally:
        store.close()
    page = html(client(db, season_file), "/competitor/ai-claude-stocks")
    assert "WRONG" not in page and "Services revenue keeps compounding" in page


def test_a_lone_surrogate_in_a_reason_is_escaped(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    # Plain ASCII text holding a JSON escape: parse_reply turns it into a lone surrogate.
    trades = '{"trades": [{"symbol": "AAPL", "action": "buy", "reason": "bad \\ud800 text"}]}'
    pick = '{"symbol": "KO", "reason": "pick \\udfff text"}'
    execute(db, "UPDATE llm_calls SET reply = ? WHERE competitor_id = 'ai-claude-stocks'", (trades,))
    execute(db, "UPDATE llm_calls SET reply = ? WHERE competitor_id = 'trailing-stop'", (pick,))
    c = client(db, season_file)
    assert "bad \\ud800 text" in reasons(c, "ai-claude-stocks")
    assert "pick \\udfff text" in reasons(c, "trailing-stop")
    assert service.model_reason(trades, "AAPL", "buy") == "bad \\ud800 text"
    assert service.report_reason({"kind": "exits", "holdings": [
        {"symbol": "A", "outcome": "sell", "reason": "\ud800"}]}, "A", 0) == "exit: \\ud800"


def test_an_unparseable_reply_gives_no_reason(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    execute(db, "UPDATE llm_calls SET reply = 'I would buy AAPL' WHERE competitor_id = 'ai-claude-stocks'")
    c = client(db, season_file)
    assert reasons(c, "ai-claude-stocks") == ["—"] * 4


def test_model_reason_rules():
    reply = json.dumps({"trades": [
        "not an object", {"symbol": 1, "action": "buy", "reason": "no"},
        {"symbol": " aapl ", "action": " BUY ", "reason": "first match"},
        {"symbol": "AAPL", "action": "buy", "reason": "second match"},
        {"symbol": "MSFT", "action": "sell", "reason": ""},
    ]})
    assert service.model_reason(reply, "AAPL", "buy") == "first match"
    assert service.model_reason(reply, "AAPL", "sell") is None
    assert service.model_reason(reply, "MSFT", "sell") is None
    pick = json.dumps({"symbol": " ko ", "reason": "picked"})
    assert service.model_reason(pick, "KO", "buy") == "picked"
    assert service.model_reason(pick, "KO", "sell") is None
    assert service.model_reason(json.dumps({"trades": "x", "symbol": "KO", "reason": "r"}), "KO", "buy") == "r"
    assert service.model_reason(json.dumps({"symbol": "KO", "reason": 5}), "KO", "buy") is None
    for bad in (None, "", "[1, 2]", "{", "1e999999999", "[" * 100000):
        assert service.model_reason(bad, "KO", "buy") is None


def test_report_reason_rules():
    assert service.report_reason(None, "A", 0) is None
    assert service.report_reason({"kind": "exits", "holdings": [
        {"symbol": "A", "outcome": "hold", "reason": None}, {"symbol": "B", "outcome": "sell", "reason": "time"}]},
        "B", 3) == "exit: time"
    assert service.report_reason({"kind": "scan", "candidates": [
        {"symbol": "A", "outcome": "no_free_slot", "rank": 1}]}, "A", 0) is None
    assert service.report_reason({"kind": "checks", "orders": [
        {"seq": 0, "symbol": "A", "reason": "hard_exit"}, {"seq": 1, "symbol": "A", "reason": "add_20"}]},
        "A", 1) == "add_20"
    assert service.report_reason({"kind": "other"}, "A", 0) is None


# ---- latest scan (AC 7) ----

def test_latest_scan_is_the_newest_real_one(tmp_path):
    season_file, db, season = seeded(tmp_path)
    c = client(db, season_file)
    page = html(c, "/competitor/oversold")
    scan = page[page.index("Latest scan"):]
    assert 'data-candidate="MRK"' in scan and 'data-candidate="LLY"' in scan and 'data-candidate="PFE"' not in scan

    def dry_scan(context):
        context.report({"kind": "scan", "run_date": "2026-11-28", "last_session": "2026-11-27", "universe": 1,
                        "free_slots": 1, "cash": Decimal(1), "position_size": Decimal(1), "counts": {},
                        "candidates": [{"rank": 1, "symbol": "ZZZ", "williams_r": Decimal(-99),
                                        "williams_r_ema": None, "trend_confirmed": False, "close": Decimal(1),
                                        "quality": None, "outcome": "already_held"}]})
        return []
    clock = FakeClock(FIXED_NOW)
    strategy = FakeStrategy("oversold", schedules=(weekly("scan", time(9, 45)),), action=dry_scan)
    result = make_runner(db, [strategy], clock, FreshQuotes(clock), season).run_now("oversold", "scan")
    assert result.status == "ok"
    page = html(c, "/competitor/oversold")
    scan = page[page.index("Latest scan"):]
    assert 'data-candidate="MRK"' in scan and "ZZZ" not in scan
    assert '<span class="badge badge-info">dry run</span>' in page


# ---- chart (AC 9) ----

def test_chart_series_and_legend(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    c = client(db, season_file)
    page = html(c, "/")
    assert page.count("<svg class=\"chart-svg\"") == 1
    assert page.count('<g id="series-') == 11
    assert len(re.findall(r'<input type="checkbox" checked data-series="series-', page)) == 11
    assert 'id="series-benchmark" class="series line-benchmark"' in page
    classes = re.findall(r'<g id="series-[^"]+" class="series ([^"]+)"', page)
    assert len(set(classes)) == 11
    for points in re.findall(r'points="([^"]+)"', page):
        assert all(re.fullmatch(r"\d+\.\d{2},\d+\.\d{2}", p) for p in points.split())
    assert "viewBox=\"0 0 800 300\"" in page
    assert re.search(r'Low <span class="mono">\$[\d,.]+</span> · High <span class="mono">\$[\d,.]+</span>', page)
    assert '<span class="mono">2026-10-31</span> to <span class="mono">2026-11-27</span>' in page
    one = html(c, "/competitor/trailing-stop")
    assert one.count('<g id="series-') == 2 and 'id="series-trailing-stop"' in one
    for text in (page, one):
        assert "<script src=" not in text
        assert not re.search(r'(src|href)="(https?:)?//', text)
        assert not re.search(r"#[0-9A-Fa-f]{3,8}\b", text)


def test_chart_coordinates_and_single_points():
    at = datetime(2027, 1, 4, 21, tzinfo=UTC)
    history = {"benchmark": [(at, Decimal("100000.00")), (at + timedelta(days=2), Decimal("101000.00"))],
               "competitors": {cid: [] for cid in IDS}}
    history["competitors"]["oversold"] = [(at + timedelta(days=1), Decimal("99000.00"), False)]
    chart = service.chart(SEASON, history, ["oversold", "wheel"])
    bench, oversold, wheel = chart["series"]
    assert bench["points"] == "10.00,150.00 790.00,10.00"
    assert oversold == {"key": "oversold", "id": "series-oversold", "label": f"{SEASON.competitors[9].name} (stocks)",
                        "classes": "line-color-4 line-dash-1", "market": "stocks", "points": None,
                        "dot": ("400.00", "290.00")}
    assert (wheel["points"], wheel["dot"]) == (None, None)
    assert (chart["low"], chart["high"], chart["first"], chart["last"]) == (
        Decimal("99000.00"), Decimal("101000.00"), "2027-01-04", "2027-01-06")
    flat = service.chart(SEASON, {"benchmark": [(at, Decimal(1))], "competitors": {}}, [])
    assert flat["series"][0]["dot"] == ("400.00", "150.00")
    assert service.chart(SEASON, {"benchmark": [], "competitors": {c: [] for c in IDS}}, IDS) == {
        "empty": True, "series": []}


# ---- design (AC 10) ----

def test_no_hex_colour_in_templates():
    found = subprocess.run(["grep", "-rnE", r"#[0-9A-Fa-f]{3,8}\b", "templates/"],
                           check=False, cwd=ROOT, capture_output=True, text=True)
    assert found.stdout == ""


def test_base_css_keeps_colour_literals_in_root():
    css = (ROOT / "static" / "css" / "base.css").read_text()
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    root = re.search(r":root\s*\{.*?\}", css, re.DOTALL)
    outside = css[:root.start()] + css[root.end():]
    assert not re.search(r"#[0-9A-Fa-f]{3,8}\b|rgba?\(|hsla?\(", outside)
    assert re.search(r"\.table-wrap\s*\{[^}]*overflow-x:\s*auto", css)
    assert "@media (max-width: 600px)" in css
    assert re.search(r"\.chart-svg\s*\{[^}]*width:\s*100%", css)
    # Outside text (run errors, model reasons) wraps, so a long token never widens the page.
    assert re.search(r"\.errors li\s*\{[^}]*overflow-wrap:\s*anywhere", css)
    assert re.search(r"td\.error-text\s*\{[^}]*overflow-wrap:\s*anywhere", css)
    assert "color-scheme: dark" in css


# ---- seed command (AC 11) ----

def test_seed_contents(tmp_path):
    _season_file, db, season = seeded(tmp_path)
    assert season.name == "sample"
    assert season.start == datetime(2026, 10, 31, 9, 30, tzinfo=NEW_YORK)
    real = load_season(ROOT / "config" / "season.toml")
    assert (season.end, season.starting_cash, season.slippage_bps, season.stale_quote_seconds,
            season.competitors) == (real.end, real.starting_cash, real.slippage_bps, real.stale_quote_seconds,
                                    real.competitors)
    conn = sqlite3.connect(db)
    try:
        q = lambda sql: conn.execute(sql).fetchall()
        statuses = dict(q("SELECT status, COUNT(*) FROM valuations GROUP BY status"))
        assert statuses["missed"] >= 1 and statuses["stale"] >= 1
        slots = [datetime.fromisoformat(r[0]) for r in q("SELECT at FROM valuations ORDER BY at")]
        from engine.valuation import valuation_slots
        assert slots == valuation_slots(season, season.start, FIXED_NOW + timedelta(microseconds=1))
        assert q("SELECT COUNT(*) FROM benchmark") == [(1,)]
        both = q("SELECT competitor_id FROM fills GROUP BY competitor_id"
                 " HAVING SUM(side = 'buy') > 0 AND SUM(side = 'sell') > 0")
        assert len(both) >= 3
        assert q("SELECT COUNT(*) FROM fills WHERE realized_pnl_cents > 0")[0][0] >= 1
        assert q("SELECT COUNT(*) FROM fills WHERE realized_pnl_cents < 0")[0][0] >= 1
        assert len(q("SELECT DISTINCT competitor_id FROM positions")) >= 3
        for cid in ("wheel", "congress"):
            assert q(f"SELECT COUNT(*) FROM runs WHERE competitor_id = '{cid}'") == [(0,)]
            assert q(f"SELECT COUNT(*) FROM fills WHERE competitor_id = '{cid}'") == [(0,)]
        run_statuses = dict(q("SELECT status, COUNT(*) FROM runs GROUP BY status"))
        assert run_statuses["error"] >= 1 and run_statuses["missed"] >= 1
        assert q("SELECT COUNT(*) FROM runs WHERE status = 'error' AND error != ''")[0][0] >= 1
        assert q("SELECT COUNT(*) FROM runs WHERE trigger = 'manual' AND dry_run = 1")[0][0] >= 1
        assert q("SELECT COUNT(*) FROM llm_calls WHERE cost_usd IS NULL")[0][0] >= 1
        assert q("SELECT COUNT(*) FROM llm_calls WHERE outcome != 'ok'")[0][0] >= 1
        ai = {r[0] for r in q("SELECT DISTINCT c.competitor_id FROM llm_calls c JOIN runs r"
                              " ON c.run_id = CAST(r.id AS TEXT) WHERE r.schedule = 'decide'")}
        assert {"ai-claude-stocks", "ai-claude-crypto"} <= ai
        kinds = {json.loads(r[0])["dict"]["kind"] for r in q("SELECT report FROM run_reports")}
        assert kinds == {"scan", "exits", "checks"}
    finally:
        conn.close()


def test_two_seeds_with_the_same_now_are_equal(tmp_path):
    _f1, db1, season1 = seeded(tmp_path, "one")
    _f2, db2, season2 = seeded(tmp_path, "two")
    assert season1 == season2
    assert metrics.leaderboard(db1, season1) == metrics.leaderboard(db2, season2)
    assert metrics.series(db1, season1) == metrics.series(db2, season2)


def test_seed_needs_no_network_or_keys(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("no network in tests")
    monkeypatch.setattr(socket, "socket", refuse)
    for key in list(os.environ):
        if "KEY" in key or "SECRET" in key or key in ("SEC_USER_AGENT", "SEASON"):
            monkeypatch.delenv(key)
    _season_file, db, _season = seeded(tmp_path)
    assert db.is_file()


def test_seed_command(tmp_path):
    out = []
    target = tmp_path / "sample dir"
    assert seed_sample.main(["--dir", str(target)], out.append, FIXED_NOW) == 0
    season_file, db = target / "sample-season.toml", target / "sample.db"
    assert out[:2] == [f"season file: {season_file}", f"database: {db}"]
    assert out[2] == f"venv/bin/python app.py --db '{db}' --season '{season_file}'"
    assert html(client(db, season_file), "/").count("data-competitor=") == 10


def test_seed_command_default_directory(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    out = []
    assert seed_sample.main([], out.append, FIXED_NOW) == 0
    (made,) = tmp_path.iterdir()
    assert made.name.startswith("market2027-sample-")
    assert out[1] == f"database: {made / 'sample.db'}"


def test_seed_command_refuses_an_existing_directory(tmp_path):
    target = tmp_path / "taken"
    target.mkdir()
    (target / "keep.txt").write_text("mine")
    out = []
    assert seed_sample.main(["--dir", str(target)], out.append, FIXED_NOW) == 2
    assert len(out) == 1 and out[0].startswith("error: ")
    assert [p.name for p in target.iterdir()] == ["keep.txt"] and (target / "keep.txt").read_text() == "mine"
    with pytest.raises(FileExistsError):
        seed(target, FIXED_NOW)
    assert [p.name for p in target.iterdir()] == ["keep.txt"]


def test_seed_command_refuses_at_the_season_end(tmp_path):
    end = load_season(ROOT / "config" / "season.toml").end
    out = []
    assert seed_sample.main(["--dir", str(tmp_path / "x")], out.append, end) == 1
    assert out[0].startswith("error: the real season ends") and list(tmp_path.iterdir()) == []
    with pytest.raises(seed_sample.Refused):
        seed(tmp_path / "y", end + timedelta(days=1))
    assert list(tmp_path.iterdir()) == []


def test_a_failing_seed_leaves_nothing(tmp_path):
    out = []
    # 28 days before this date is outside the market calendar: the run fails after the directory is made.
    assert seed_sample.main(["--dir", str(tmp_path / "x")], out.append, datetime(2026, 1, 10, tzinfo=UTC)) == 1
    assert out[0].startswith("error: ") and list(tmp_path.iterdir()) == []


def test_seed_script_runs(tmp_path):
    target = tmp_path / "cli"
    result = subprocess.run([sys.executable, "scripts/seed_sample.py", "--dir", str(target)],
                            check=False, cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == f"season file: {target / 'sample-season.toml'}"
    assert lines[2].startswith("venv/bin/python app.py --db ") and " --season " in lines[2]
    assert result.stderr == ""
    again = subprocess.run([sys.executable, "scripts/seed_sample.py", "--dir", str(target)],
                           check=False, cwd=ROOT, capture_output=True, text=True)
    assert again.returncode == 2 and again.stdout.startswith("error: ")


def test_app_season_needs_db():
    result = subprocess.run([sys.executable, "app.py", "--season", "x.toml"],
                            check=False, cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 2 and "--season needs --db" in result.stderr
    with pytest.raises(ValueError):
        create_app(season_file=Path("x.toml"))
