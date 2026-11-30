"""The wheel's competitor page: Open cycles, premium collected, collateral reserved and settlement reasons."""
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from app import create_app
from blueprints.leaderboard import service
from engine.ledger import Ledger, OrderRequest
from engine.season import init_season, season_toml
from engine.strategy import STATE_SCHEMA, StateStore
from marketdata.base import Quote
from marketdata.calendar import NEW_YORK, MarketCalendar
from tests.runner_fakes import SEASON, FakeClock
from tests.test_leaderboard import Page, html, snapshot_of

D = Decimal
W = "wheel"
ROOT = Path(__file__).resolve().parent.parent
PAGE_NOW = datetime(2027, 1, 16, 12, 0, tzinfo=NEW_YORK)  # a Saturday: ABC's 01-15 put has expired


def ny(*args):
    return datetime(*args, tzinfo=NEW_YORK)


def wheel_db(tmp_path, cycles=True):
    """XYZ: an open put; QQQ: assigned, then a call; ABC: a put awaiting settlement."""
    season_file = tmp_path / "season.toml"
    season_file.write_text(season_toml(SEASON))
    db = tmp_path / "season.db"
    init_season(db, SEASON)
    clock = FakeClock(ny(2027, 1, 4, 10, 0))
    led = Ledger(db, SEASON, MarketCalendar(), clock)
    keys = iter(range(100))

    def sell(symbol, side, contracts, bid, ask, at):
        clock.now = at
        quote = Quote(symbol, "option", (D(bid) + D(ask)) / 2, D(bid), D(ask), at, "fake")
        result = led.submit(OrderRequest(W, f"k{next(keys)}", symbol, "option", side, quantity=contracts), quote)
        assert result.status == "filled", result

    try:
        sell("QQQ270108P00090000", "sell", 2, "1.00", "1.10", ny(2027, 1, 4, 10, 0))  # premium 200.00
        clock.now = ny(2027, 1, 8, 16, 0)
        assert led.settle_option(W, "QQQ270108P00090000", D("85.00")) == "assigned"
        sell("XYZ270122P00045000", "sell", 1, "0.50", "0.60", ny(2027, 1, 5, 10, 0))  # an earlier XYZ cycle: +50
        sell("XYZ270122P00045000", "buy", 1, "0.10", "0.20", ny(2027, 1, 6, 10, 0))  # -20
        sell("QQQ270125C00099000", "sell", 2, "0.50", "0.60", ny(2027, 1, 11, 10, 0))  # premium 100.00
        sell("XYZ270125P00045000", "sell", 4, "0.80", "0.90", ny(2027, 1, 11, 10, 5))  # premium 320.00
        sell("ABC270115P00020000", "sell", 5, "0.40", "0.50", ny(2027, 1, 11, 10, 10))  # premium 200.00
    finally:
        led.close()
    conn = sqlite3.connect(db)
    try:
        conn.execute(STATE_SCHEMA)
        if cycles:
            store = StateStore(conn, W, clock)
            store.set("cycles", {
                "XYZ": {"started_at": ny(2027, 1, 11, 9, 40).isoformat(), "phase": "put"},
                "QQQ": {"started_at": ny(2027, 1, 4, 9, 40).isoformat(), "phase": "call"},
                "ABC": {"started_at": ny(2027, 1, 11, 9, 40).isoformat(), "phase": "put"},
            })
            store.write()
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return season_file, db


def client(db, season_file, now=PAGE_NOW):
    return create_app(lambda: now, db_path=db, season_file=season_file).test_client()


def test_open_cycles_card(tmp_path):
    season_file, db = wheel_db(tmp_path)
    before = db.read_bytes()
    schema = snapshot_of(db)
    text = html(client(db, season_file), "/competitor/wheel")
    page = Page(text)
    assert "<h2>Open cycles</h2>" in text
    assert page.col("premium") == "$850.00"  # 200 + 50 - 20 + 100 + 320 + 200; settlement legs at 0
    assert page.col("reserved") == "$28,000.00"  # XYZ 18,000.00 + ABC 10,000.00
    rows = {attrs: cols for attrs, cols in _cycles(text)}
    assert rows["ABC"] == {"phase": "awaiting settlement", "contract": "ABC270115P00020000", "kind": "put",
                           "strike": "$20.00", "expiry": "2027-01-15", "contracts": "5",
                           "option_premium": "$200.00", "shares": "—", "cycle_premium": "$200.00"}
    assert rows["QQQ"] == {"phase": "call", "contract": "QQQ270125C00099000", "kind": "call", "strike": "$99.00",
                           "expiry": "2027-01-25", "contracts": "2", "option_premium": "$100.00", "shares": "200",
                           "stock_cost": "$90.00", "cycle_premium": "$300.00"}
    assert rows["XYZ"] == {"phase": "put", "contract": "XYZ270125P00045000", "kind": "put", "strike": "$45.00",
                           "expiry": "2027-01-25", "contracts": "4", "option_premium": "$320.00", "shares": "—",
                           "cycle_premium": "$320.00"}  # the earlier XYZ cycle's fills are not counted
    mono = {}
    for name, parts, in_mono, _depth in page.cells:
        if "".join(parts).strip() != "—":  # numbers are monospace; a dash is not a number
            mono[name] = mono.get(name, True) and in_mono
    for col in ("premium", "reserved", "contract", "strike", "expiry", "contracts", "option_premium", "shares",
                "stock_cost", "cycle_premium"):
        assert mono[col], col
    assert all(page.tables_wrapped)
    # Started and Phase may wrap, so the 12 columns fit at desktop width (case 024); Started only
    # between the date and the time.
    assert '<td class="mono wrap started">2027-01-11 09:40 ET</td>' in text
    css = (ROOT / "static" / "css" / "base.css").read_text()
    assert "table.data td.started {\n  min-width: calc(10ch + 16px);" in css
    assert '<td class="wrap" data-col="phase"><span class="badge badge-warning">awaiting settlement</span></td>' in text
    # The settlement fills give their note as the reason.
    reasons = [cols["reason"] for _k, cols in page.rows if "reason" in cols]
    note = "assigned: QQQ put 90 expired 2027-01-08, close 85.00"
    assert reasons.count(note) == 2
    assert db.read_bytes() == before
    assert snapshot_of(db) == schema


def _cycles(text):
    page = Page(text)
    keys = [line.split('"')[1] for line in text.splitlines() if "data-cycle=" in line]
    cycle_rows = [cols for _k, cols in page.rows if "cycle_premium" in cols]
    return list(zip(keys, cycle_rows, strict=True))


def test_no_state_shows_no_open_cycles(tmp_path):
    season_file, db = wheel_db(tmp_path, cycles=False)
    text = html(client(db, season_file), "/competitor/wheel")
    assert "No open cycles" in text
    # The empty-state line keeps the same gap below the measures as a table (case 026).
    css = (ROOT / "static" / "css" / "base.css").read_text()
    assert ".measures + .table-wrap,\n.measures + p {\n  margin-top: 16px;" in css
    assert Page(text).col("reserved") == "$28,000.00"


def test_no_runner_tables_shows_no_open_cycles(tmp_path):
    season_file = tmp_path / "season.toml"
    season_file.write_text(season_toml(SEASON))
    db = tmp_path / "season.db"
    init_season(db, SEASON)
    text = html(client(db, season_file), "/competitor/wheel")
    assert "No open cycles" in text and Page(text).col("premium") == "$0.00"


def test_other_pages_have_no_cycles_card(tmp_path):
    season_file, db = wheel_db(tmp_path)
    c = client(db, season_file)
    for cid in ("oversold", "trailing-stop"):
        assert "Open cycles" not in html(c, f"/competitor/{cid}")


def test_open_report_reason():
    report = {"kind": "open", "outcome": "open_put", "orders": [{"seq": 0, "symbol": "X", "reason": "open_put"}]}
    assert service.report_reason(report, "X", 0) == "open_put"
    assert service.report_reason(report, "X", 1) is None
