"""The status page (`/status`) and the leaderboard's Season changes card."""
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app import CHANGELOG, create_app
from blueprints.leaderboard import service as leaderboard_service
from blueprints.status import service
from engine import ledger
from engine.backup import backup
from engine.registry import build_registry
from engine.runner import Runner
from engine.season import heartbeat_path, init_season, load_season
from engine.valuation import Valuer
from llm.usage import UsageStore
from marketdata.calendar import NEW_YORK
from tests.runner_fakes import ROOT, FreshQuotes

NOW = datetime(2027, 1, 8, 16, 31, tzinfo=NEW_YORK)  # Friday, after the close
TOKEN = "x" * 5000


def ny(*args):
    return datetime(*args, tzinfo=NEW_YORK)


def utc(at):
    return at.astimezone(UTC).isoformat()


class Setup:
    def __init__(self, tmp_path, now=NOW):
        self.tmp = tmp_path
        self.season_file = tmp_path / "season.toml"
        self.season_file.write_text((ROOT / "config" / "season.toml").read_text())
        self.season = load_season(self.season_file)
        self.db = tmp_path / "season.db"
        init_season(self.db, self.season)
        self.now = now
        self.heartbeat = heartbeat_path(self.db)

    def tables(self):
        """Create the runner, valuation and llm_calls tables, as the worker does."""
        def clock():
            return self.now

        Runner(self.db, self.season, build_registry(self.season, {}), None, clock)
        Valuer(self.db, self.season, FreshQuotes(clock), clock)
        UsageStore(self.db, clock).close()

    def execute(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            cursor = conn.execute(sql, params)
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    def run(self, competitor, schedule, slot_at, status, error=None, created_at=None):
        return self.execute(
            "INSERT INTO runs (competitor_id, schedule, slot_at, trigger, dry_run, status, order_count, error,"
            " created_at) VALUES (?, ?, ?, 'schedule', 0, ?, 0, ?, ?)",
            (competitor, schedule, None if slot_at is None else utc(slot_at), status, error,
             utc(created_at or slot_at or self.now)))

    def order(self, run_id, seq, symbol, reason, asset_class="stock"):
        self.execute("INSERT INTO run_orders (run_id, seq, symbol, asset_class, side, quantity, status,"
                     " reject_reason) VALUES (?, ?, ?, ?, 'buy', '1', 'rejected', ?)",
                     (run_id, seq, symbol, asset_class, reason))

    def valuation(self, at, status):
        self.execute("INSERT INTO valuations (at, trigger, status, created_at) VALUES (?, 'schedule', ?, ?)",
                     (utc(at), status, utc(at)))

    def call(self, competitor, slot, outcome, error=None, provider="anthropic", model="claude-x"):
        usage = UsageStore(self.db, lambda: self.now)
        try:
            usage.record(competitor_id=competitor, run_id="1", slot=slot, provider=provider, model=model,
                         used_backup=False, attempt=1, outcome=outcome, error=error, input_tokens=1,
                         output_tokens=1, latency_ms=1, cost_usd=None, system_prompt="s", prompt="p", reply=None)
        finally:
            usage.close()

    def client(self):
        return create_app(lambda: self.now, db_path=self.db, season_file=self.season_file).test_client()

    def page(self, url="/status", status=200):
        response = self.client().get(url)
        assert response.status_code == status, response.get_data(as_text=True)
        return response.get_data(as_text=True)


@pytest.fixture
def s(tmp_path):
    return Setup(tmp_path)


def text(html):
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def row(html, key):
    match = re.search(rf'<tr data-competitor="{key}">(.*?)</tr>', html, re.DOTALL)
    return text(match[1])


def card(html, css):
    match = re.search(rf'<div class="card {css}"[^>]*>(.*?)\n</div>', html, re.DOTALL)
    return match[1]


# ---- worker ----

def test_worker_running(s):
    s.heartbeat.write_text(f"{utc(s.now - timedelta(seconds=30))} 4242\n")
    worker = text(card(s.page(), "worker"))
    assert worker == "Worker Worker running pid 4242 , last heartbeat 2027-01-08 16:30 ET"


def test_worker_not_responding(s):
    s.heartbeat.write_text(f"{utc(s.now - timedelta(seconds=61))} 4242\n")
    assert text(card(s.page(), "worker")) == (
        "Worker Worker not responding last heartbeat 2027-01-08 16:29 ET (pid 4242 )")
    for junk in ("garbage", "2027-01-08T21:31:00 4242", "2027-01-08T21:31:00+00:00 pid", "", "\xff\xfe"):
        s.heartbeat.write_bytes(junk.encode("latin-1"))
        worker = text(card(s.page(), "worker"))
        assert worker == "Worker Worker not responding heartbeat unreadable", junk


def test_worker_stopped(s):
    assert "Worker stopped" in text(card(s.page(), "worker"))


# ---- runs and next runs ----

def test_last_and_next_runs(s):
    s.tables()
    s.run("trailing-stop", "checks", ny(2027, 1, 8, 15, 55), "ok")
    s.run("trailing-stop", "pick", ny(2027, 1, 4, 9, 35), "ok")
    s.run("ai-claude-crypto", "stops", ny(2027, 1, 8, 16, 30), "error", "RuntimeError: boom")
    s.run("ai-claude-crypto", "decide", None, "ok")  # a manual run is not a scheduled run
    s.valuation(ny(2027, 1, 8, 16, 0), "stale")
    html = s.page()
    assert row(html, "trailing-stop") == (
        "Weekly pick with ladder and trailing stop trailing-stop 2027-01-08 15:55 ET checks ok"
        " 2027-01-11 09:30 ET checks")
    assert row(html, "ai-claude-crypto") == (
        "AI portfolio, Claude ai-claude-crypto 2027-01-08 16:30 ET stops error 2027-01-08 17:00 ET stops")
    assert row(html, "oversold") == (
        "Oversold S&amp;P 500 stocks that pass a quality filter oversold No run yet — — 2027-01-11 09:30 ET stops")
    assert row(html, "congress") == ("Mirror a politician&#39;s disclosed trades congress No run yet — —"
                                     " 2027-01-11 09:30 ET checks")
    runs = text(card(html, "runs"))
    assert "Next valuation snapshot: 2027-01-09 16:00 ET" in runs
    assert "Latest valuation snapshot: 2027-01-08 16:00 ET stale" in runs


def test_next_runs_before_the_season_and_at_its_end(tmp_path):
    (tmp_path / "a").mkdir()
    early = Setup(tmp_path / "a", ny(2027, 1, 1, 12, 0))
    html = early.page()
    assert row(html, "trailing-stop").endswith("2027-01-04 09:30 ET checks")
    assert row(html, "ai-claude-crypto").endswith("2027-01-04 09:30 ET stops")
    assert "Next valuation snapshot: 2027-01-04 16:00 ET" in text(html)
    late = Setup(tmp_path, ny(2027, 12, 31, 15, 58))
    html = late.page()
    assert row(html, "trailing-stop").endswith("— —")
    assert "Next valuation snapshot: 2027-12-31 16:00 ET" in text(html)


def test_a_competitor_without_a_strategy(s, monkeypatch):
    real = leaderboard_service.IMPLEMENTATIONS
    monkeypatch.setattr(service, "build_registry",
                        lambda season: build_registry(season, {k: v for k, v in real.items() if k != "wheel"}))
    assert row(s.page(), "wheel") == ("Cash-secured puts and covered calls wheel not implemented No run yet — — — —")


# ---- backups ----

def test_newest_backup_and_overdue(s):
    assert "No backup yet" in text(card(s.page(), "backups"))
    assert "Backup overdue" in s.page()  # the season started more than 26 hours ago with no backup
    first = backup(s.db, s.season_file, s.season, ny(2027, 1, 7, 14, 0))
    html = card(s.page(), "backups")
    assert "Newest backup: 2027-01-07 14:00 ET" in text(html) and str(first) in html
    assert "Backup overdue" in html  # 26.5 hours
    newer = backup(s.db, s.season_file, s.season, ny(2027, 1, 7, 17, 0))
    html = card(s.page(), "backups")
    assert "Newest backup: 2027-01-07 17:00 ET" in text(html) and str(newer) in html
    assert "Backup overdue" not in html


def test_no_overdue_backup_before_the_season(tmp_path):
    pre = Setup(tmp_path, ny(2026, 12, 20, 12, 0))
    assert "Backup overdue" not in pre.page()


# ---- errors and failures ----

def test_newest_20_errors(s):
    s.tables()
    for i in range(25):
        s.run("oversold", "stops", ny(2027, 1, 5, 10, 0) + timedelta(minutes=30 * i),
              "error" if i % 2 else "interrupted", f"Error number {i}")
    s.run("wheel", "checks", ny(2027, 1, 8, 9, 30), "ok")
    html = card(s.page(), "errors-card")
    rows = re.findall(r'<tr data-row="error">(.*?)</tr>', html, re.DOTALL)
    assert len(rows) == 20
    assert text(rows[0]) == "2027-01-05 22:00 ET oversold stops interrupted Error number 24"
    assert text(rows[1]) == "2027-01-05 21:30 ET oversold stops error Error number 23"
    assert not re.search(r"Error number [0-4]<", html)


def test_data_failures(s):
    s.tables()
    run = s.run("trailing-stop", "checks", ny(2027, 1, 8, 10, 0), "ok")
    s.order(run, 0, "AAPL", "missing_quote")
    s.order(run, 1, "MSFT", "stale_quote")
    s.order(run, 2, "NVDA", "insufficient_cash")
    s.valuation(ny(2027, 1, 5, 16, 0), "missed")
    s.valuation(ny(2027, 1, 6, 16, 0), "stale")
    s.valuation(ny(2027, 1, 7, 16, 0), "ok")
    html = card(s.page(), "data-failures")
    assert re.findall(r'data-col="(\w+)">(\d+)<', html) == [
        ("missing_quote", "1"), ("stale_quote", "1"), ("stale", "1"), ("missed", "1")]
    orders = [text(r) for r in re.findall(r'<tr data-row="data-order">(.*?)</tr>', html, re.DOTALL)]
    assert orders == ["2027-01-08 10:00 ET trailing-stop checks MSFT stock stale_quote",
                      "2027-01-08 10:00 ET trailing-stop checks AAPL stock missing_quote"]
    snapshots = [text(r) for r in re.findall(r'<tr data-row="data-snapshot">(.*?)</tr>', html, re.DOTALL)]
    assert snapshots == ["2027-01-06 16:00 ET stale schedule", "2027-01-05 16:00 ET missed schedule"]
    assert "No data failures" not in html


def test_model_failures(s):
    s.tables()
    s.call("ai-claude-stocks", "claude", "ok")
    s.call("ai-claude-stocks", "claude", "provider_error", "HTTP 529 overloaded")
    s.call("trailing-stop", "picker", "invalid_reply", "reply rejected by validate: pick refused")
    s.call("ai-openai-stocks", "openai", "ok", provider="openai", model="gpt-x")
    html = card(s.page(), "model-failures")
    slots = {key: text(r) for key, r in re.findall(r'<tr data-row="slot-(\w+)">(.*?)</tr>', html, re.DOTALL)}
    assert slots == {"claude": "claude 2 1", "openai": "openai 1 0", "picker": "picker 1 1"}
    rows = [text(r) for r in re.findall(r'<tr data-row="model-failure">(.*?)</tr>', html, re.DOTALL)]
    assert rows == [
        ("2027-01-08 16:31 ET trailing-stop picker anthropic claude-x invalid_reply"
         " reply rejected by validate: pick refused"),
        "2027-01-08 16:31 ET ai-claude-stocks claude anthropic claude-x provider_error HTTP 529 overloaded"]


def snapshot_of(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
    finally:
        conn.close()


def test_a_fresh_database_has_no_failures_and_gets_no_table(s):
    before = snapshot_of(s.db)
    html = s.page()
    assert "No errors" in html and "No data failures" in html and "No model failures" in html
    assert "No run yet" in html and "No snapshot yet" in html
    assert snapshot_of(s.db) == before


def test_outside_text_is_escaped_and_wraps(s):
    s.tables()
    s.run("oversold", "scan", ny(2027, 1, 4, 9, 45), "error", f"<script>alert(1)</script> {TOKEN}")
    run = s.run("congress", "mirror", ny(2027, 1, 4, 9, 35), "ok")
    s.order(run, 0, "<b>X</b>", "missing_quote")
    s.call("congress", "picker", "provider_error", f"<script>bad</script> {TOKEN}", model="<i>m</i>")
    html = s.page()
    assert "<script>" not in html and "<b>X" not in html and "<i>m" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert f'<td class="error-text wide">&lt;script&gt;alert(1)&lt;/script&gt; {TOKEN}' in html
    assert f'<td class="error-text wide">&lt;script&gt;bad&lt;/script&gt; {TOKEN}' in html
    css = (ROOT / "static" / "css" / "base.css").read_text()
    assert re.search(r"td\.error-text\s*\{[^}]*overflow-wrap:\s*anywhere", css)
    assert html.count('class="table-wrap"') == html.count("<table")


def test_the_page_changes_nothing(s):
    s.tables()
    s.run("oversold", "scan", ny(2027, 1, 4, 9, 45), "ok")
    s.heartbeat.write_text(f"{utc(s.now)} 4242\n")
    backup(s.db, s.season_file, s.season, ny(2027, 1, 7, 17, 0))
    before = {p.name: p.read_bytes() for p in s.tmp.rglob("*") if p.is_file() and not p.name.endswith(("-wal", "-shm"))}
    client = s.client()
    for _ in range(2):
        assert client.get("/status").status_code == 200
    for method in (client.post, client.put, client.patch, client.delete):
        assert method("/status").status_code == 405
    after = {p.name: p.read_bytes() for p in s.tmp.rglob("*") if p.is_file() and not p.name.endswith(("-wal", "-shm"))}
    assert after == before


def test_the_status_route_is_get_only():
    [rule] = [r for r in create_app().url_map.iter_rules() if r.rule == "/status"]
    assert rule.methods <= {"GET", "HEAD", "OPTIONS"}


def test_the_service_takes_no_lock_and_never_runs_anything():
    source = (ROOT / "blueprints" / "status" / "service.py").read_text()
    for name in ("worker_lock(", "worker_lock_holder(", "flock", ".run(", "run_slot", "run_now", "snapshot_",
                 "latest_quotes", "complete_json", "record("):
        assert name not in source


def test_missing_season_file_missing_database_and_locked_database(s, monkeypatch):
    for url in ("/", "/status"):
        no_file = create_app(lambda: NOW, db_path=s.db, season_file=s.tmp / "none.toml").test_client().get(url)
        assert no_file.status_code == 200 and "is not initialised." in no_file.get_data(as_text=True)
        no_db = create_app(lambda: NOW, db_path=s.tmp / "none.db", season_file=s.season_file).test_client().get(url)
        assert no_db.status_code == 200
        assert ("No season database yet: run venv/bin/python scripts/season.py init"
                in text(no_db.get_data(as_text=True)))
    assert not (s.tmp / "none.db").exists()
    monkeypatch.setattr(ledger, "BUSY_TIMEOUT_MS", 100)
    conn = sqlite3.connect(s.db, isolation_level=None)
    conn.execute("PRAGMA locking_mode = EXCLUSIVE")
    conn.execute("BEGIN EXCLUSIVE")
    conn.execute("UPDATE cash SET cash_cents = 1")
    try:
        for url in ("/", "/status"):
            page = s.page(url, 500)
            assert '<p class="error-line">error: database is locked</p>' in page and "Traceback" not in page
    finally:
        conn.execute("ROLLBACK")
        conn.close()


def test_the_nav_links_leaderboard_and_status(s):
    html = s.page("/")
    assert '<a href="/">Leaderboard</a>' in html and '<a href="/status">Status</a>' in html


def strip(html):
    match = re.search(r'<section class="card strip" aria-label="Season and status">(.*?)</section>', html, re.DOTALL)
    assert html.count('class="card strip"') == 1 and not re.search(r'class="card (season|status)"', html)
    return " ".join(re.sub(r"<[^>]+>", "", match[1]).split())


def test_the_strip_shows_only_the_season_items(s):
    s.tables()
    s.valuation(ny(2027, 1, 7, 16, 0), "missed")
    s.run("wheel", "checks", ny(2027, 1, 8, 15, 55), "missed")
    assert strip(s.page()) == "Season 2027 Running 2027-01-04 09:30 – 2027-12-31 16:00 ET"
    assert "Missed snapshots" in strip(s.page("/"))


def test_the_strip_without_a_database(s):
    client = create_app(lambda: NOW, db_path=s.tmp / "none.db", season_file=s.season_file).test_client()
    for url in ("/", "/status"):
        assert strip(client.get(url).get_data(as_text=True)) == (
            "Season 2027 Running 2027-01-04 09:30 – 2027-12-31 16:00 ET"
            " No season database yet: run venv/bin/python scripts/season.py init")


# ---- the Season changes card (AC 10) ----

def changes_page(s, content):
    path = s.tmp / "CHANGELOG-season.md"
    if content is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(content)
    app = create_app(lambda: s.now, db_path=s.db, season_file=s.season_file)
    app.config["SEASON_CHANGELOG"] = path
    response = app.test_client().get("/")
    assert response.status_code == 200
    return card(response.get_data(as_text=True), "season-changes")


LOG = b"""# Season changelog

- 2027-01-02 not-an-entry: before the Entries section

## Entries
- 2027-01-01 season-2027-r1 launch: the season starts
- 2027-02-10 season-2027-r2 fix: congress <b>parser</b> keeps the owner column
- 2027-01-20 season-2027-r1 restore: database restored from the 17:00 backup; 09:30 to 11:00 missed
- 2027-03-01 season-2027-r3 swap: an unknown kind
- 2027-13-01 season-2027-r3 model: a bad date
- 2027-03-05 season-2027-r3 model: openai slot moved to gpt-6.3

## Notes
- 2027-04-01 season-2027-r9 fix: not an entry either
"""


def test_season_changes_newest_first_with_badges(s):
    html = changes_page(s, LOG)
    rows = re.findall(r'<li data-row="change">(.*?)</li>', html, re.DOTALL)
    assert [text(r) for r in rows] == [
        "2027-03-05 season-2027-r3 model openai slot moved to gpt-6.3",
        "2027-02-10 season-2027-r2 fix congress &lt;b&gt;parser&lt;/b&gt; keeps the owner column",
        "2027-01-20 season-2027-r1 restore database restored from the 17:00 backup; 09:30 to 11:00 missed",
        "2027-01-01 season-2027-r1 launch the season starts",
        "unreadable entry - 2027-03-01 season-2027-r3 swap: an unknown kind",
        "unreadable entry - 2027-13-01 season-2027-r3 model: a bad date",
    ]
    assert '<span class="badge badge-warning">fix</span>' in html
    assert '<span class="badge badge-info">launch</span>' in html
    assert html.count('<span class="badge badge-warning">unreadable entry</span>') == 2


def test_season_changes_missing_empty_and_not_utf8(s):
    assert "No season changes logged" in changes_page(s, None)
    assert "No season changes logged" in changes_page(s, b"# Season changelog\n\n## Entries\n")
    html = changes_page(s, b"## Entries\n- 2027-01-01 r1 launch: caf\xe9\n")
    assert re.search(r'<p class="error-line">error: &#39;utf-8&#39; codec can&#39;t decode byte 0xe9', html)


def test_season_changes_card_without_a_database(s):
    app = create_app(lambda: s.now, db_path=s.tmp / "none.db", season_file=s.season_file)
    assert "No season changes logged" in app.test_client().get("/").get_data(as_text=True)


def test_the_committed_changelog_reads(s):
    found = leaderboard_service.season_changes(CHANGELOG)
    assert found["error"] is None
    assert all("raw" not in e for e in found["entries"])
    assert os.path.exists(CHANGELOG)


# ---- round 2: read errors ----

def test_an_unreadable_backup_toml_is_an_error_line_in_its_card(s):
    s.tables()
    folder = s.tmp / "backups"
    folder.mkdir()
    (folder / "2027-20270107T220000Z.db").write_bytes(b"x")
    (folder / "2027-20270107T220000Z.toml").mkdir()  # reading it raises IsADirectoryError
    html = s.page()
    backups = card(html, "backups")
    assert '<p class="error-line">error: [Errno 21] Is a directory:' in backups
    assert "Traceback" not in html and "No errors" in html and "Worker stopped" in html


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list a folder with mode 000")
def test_a_backup_folder_that_cannot_be_listed_reads_as_empty(s):
    s.tables()
    folder = s.tmp / "backups"
    folder.mkdir()
    backup(s.db, s.season_file, s.season, ny(2027, 1, 7, 14, 0))
    folder.chmod(0o000)
    try:
        html = s.page()
    finally:
        folder.chmod(0o755)
    backups = card(html, "backups")
    assert "No backup yet" in text(backups) and "error:" not in backups
    assert "Backup overdue" in html and "Traceback" not in html


def test_a_database_of_another_season_is_500_as_on_the_leaderboard(s, tmp_path):
    dev = tmp_path / "dev.db"
    init_season(dev, load_season(ROOT / "config" / "season-dev.toml"))
    client = create_app(lambda: NOW, db_path=dev, season_file=s.season_file).test_client()
    for url in ("/", "/status"):
        response = client.get(url)
        page = response.get_data(as_text=True)
        assert response.status_code == 500, url
        assert (f'<p class="error-line">error: database {dev} has no competitor &#39;ai-claude-stocks&#39;;'
                " check --db and --season</p>") in page
