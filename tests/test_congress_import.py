import io
import itertools
import logging
import sqlite3
import zipfile
from contextlib import closing
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import requests

from marketdata.congress import store as store_module
from marketdata.congress.base import CongressDataError, Filing, FilingResult
from marketdata.congress.house import parse_ptr
from marketdata.congress.importer import LOOKBACK_DAYS, import_disclosures
from marketdata.congress.store import CongressStore
from scripts import import_congress
from tests.congress_fakes import (
    CASE,
    HERN,
    INDEX_2025,
    INDEX_2026,
    NOW,
    PAPER_ID,
    FakeResponse,
    index_zip,
    make_source,
    make_store,
    member,
    pdf_url,
)
from tests.test_congress_house import END, HEADER

INDEXES = [INDEX_2026, INDEX_2025]
ALL_PDFS = [pdf_url(HERN), pdf_url(CASE), pdf_url(PAPER_ID)]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test made a real HTTP request")
    monkeypatch.setattr(requests.Session, "request", refuse)


def rows(store, table):
    with closing(sqlite3.connect(store.path)) as conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3").fetchall()


def statuses(store):
    with closing(sqlite3.connect(store.path)) as conn:
        return dict(conn.execute("SELECT doc_id, status FROM filings").fetchall())


class TextSource:
    """A DisclosureSource whose filings' PDFs are given as text."""
    name = "text"

    def __init__(self, texts, filing_date=date(2026, 11, 20)):
        self.texts = texts
        self.filing_date = filing_date

    def filings(self, year):
        if year != 2026:
            return []
        return [Filing(source=self.name, doc_id=doc_id, chamber="house", first_name="Jane", last_name="Doe",
                       suffix=None, state_district="CA01", filing_date=self.filing_date, year=year)
                for doc_id in self.texts]

    def transactions(self, filing):
        return parse_ptr(self.texts[filing.doc_id])


# --- One import ---

def test_an_import_stores_the_window_filings_with_their_status_and_first_seen_at(tmp_path):
    source, session, _time = make_source()
    store = make_store(tmp_path)
    summary = import_disclosures(source, store, NOW)
    assert session.urls() == INDEXES + ALL_PDFS  # newest filing first; Alford (3/31) is outside the window
    assert summary.new_filings == {"parsed": 2, "paper": 1, "parse_error": 0}
    assert (summary.new_transactions, summary.conflicts, summary.errors, summary.blocked) == (13, 0, [], False)
    assert statuses(store) == {HERN: "parsed", CASE: "parsed", PAPER_ID: "paper"}
    with closing(sqlite3.connect(store.path)) as conn:
        assert {row[0] for row in conn.execute("SELECT first_seen_at FROM filings")} == {"2026-11-28T14:00:00+00:00"}
        hern = conn.execute("SELECT row_number, ticker, transaction_date, amount_low, amount_high FROM transactions"
                            " WHERE doc_id = ? ORDER BY row_number", (HERN,)).fetchall()
        case = conn.execute("SELECT * FROM transactions WHERE doc_id = ?", (CASE,)).fetchone()
    assert len(hern) == 12 and hern[7] == (8, "ROK", "2026-11-17", 50001, 100000) == (8, *hern[8][1:])
    assert type(hern[0][3]) is int
    assert case == ("house_clerk", CASE, 1, "SP", "Apple Inc. - Common Stock", "AAPL", "ST", "purchase",
                    "2026-11-16", "2026-11-21", 1001, 15000, "New", "Automatic stock dividend reinvestment")


def test_a_repeat_import_adds_nothing_changes_no_first_seen_at_and_fetches_no_pdf(tmp_path):
    source, session, _time = make_source()
    store = make_store(tmp_path)
    import_disclosures(source, store, NOW)
    before = (rows(store, "filings"), rows(store, "transactions"))
    session.calls.clear()
    summary = import_disclosures(source, store, NOW + timedelta(hours=1))
    assert session.urls() == INDEXES
    assert (rows(store, "filings"), rows(store, "transactions")) == before
    assert summary.new_filings == {"parsed": 0, "paper": 0, "parse_error": 0} and summary.new_transactions == 0


def test_a_changed_member_name_is_a_conflict_and_the_stored_row_stays(tmp_path, caplog):
    source, session, _time = make_source()
    store = make_store(tmp_path)
    import_disclosures(source, store, NOW)
    before = rows(store, "filings")
    renamed = index_zip(2026, member(CASE, "11/21/2026", last="Changed", first="Ed", state="HI01", year=2026))
    session.replies[INDEX_2026] = FakeResponse(content=renamed)
    with caplog.at_level(logging.WARNING, logger="marketdata.congress.importer"):
        summary = import_disclosures(source, store, NOW)
    assert summary.conflicts == 1 and rows(store, "filings") == before
    assert f"{CASE}: the index differs" in caplog.text


def test_filings_older_than_60_days_or_dated_after_today_are_not_fetched_or_stored(tmp_path):
    today = NOW.astimezone(ZoneInfo("America/New_York")).date()
    edge = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%m/%d/%Y")
    old = (today - timedelta(days=LOOKBACK_DAYS + 1)).strftime("%m/%d/%Y")
    future = (today + timedelta(days=1)).strftime("%m/%d/%Y")
    index = index_zip(2025, member("111", edge) + member("222", old) + member("333", future))
    source, session, _time = make_source({INDEX_2025: FakeResponse(content=index)})
    store = make_store(tmp_path)
    summary = import_disclosures(source, store, NOW)
    assert "20034201" not in session.urls() and pdf_url("222", 2025) not in session.urls()
    assert pdf_url("333", 2025) not in session.urls()
    assert session.urls()[-1] == pdf_url("111", 2025)  # the 60th day is in; its PDF 404s
    assert set(statuses(store)) == {HERN, CASE, PAPER_ID}
    assert summary.errors == ["111: 111.pdf: HTTP 404"]


def test_the_window_uses_the_new_york_date():
    late = datetime(2027, 1, 1, 4, 30, tzinfo=ZoneInfo("UTC"))  # still 2026-12-31 in New York
    source, session, _time = make_source()
    import_disclosures(source, CongressStore("/nonexistent/never-written.db"), late, limit=0)
    assert session.urls() == INDEXES


def test_limit_keeps_the_newest_window_filings_so_a_repeat_fetches_nothing(tmp_path):
    source, session, _time = make_source()
    store = make_store(tmp_path)
    summary = import_disclosures(source, store, NOW, limit=1)
    assert session.urls() == INDEXES + [pdf_url(HERN)] and summary.fetched == 1
    session.calls.clear()
    assert import_disclosures(source, store, NOW, limit=1).fetched == 0 and session.urls() == INDEXES
    session.calls.clear()
    import_disclosures(source, store, NOW, limit=2)
    assert session.urls() == INDEXES + [pdf_url(CASE)]
    session.calls.clear()
    import_disclosures(source, store, NOW, limit=5)
    assert session.urls() == INDEXES + [pdf_url(PAPER_ID)]


def test_a_naive_now_is_refused(tmp_path):
    source, session, _time = make_source()
    with pytest.raises(ValueError):
        import_disclosures(source, make_store(tmp_path), datetime(2026, 11, 28))
    assert session.calls == []


# --- Failures ---

@pytest.mark.parametrize("status", [429, 403])
def test_429_on_a_pdf_stops_the_run_and_keeps_the_earlier_filings(tmp_path, status):
    source, session, _time = make_source({pdf_url(CASE): FakeResponse(status)})
    store = make_store(tmp_path)
    summary = import_disclosures(source, store, NOW)
    assert session.urls() == INDEXES + [pdf_url(HERN), pdf_url(CASE)]
    assert summary.blocked and statuses(store) == {HERN: "parsed"}
    assert summary.errors == [f"{CASE}: blocked: {CASE}.pdf: HTTP {status}"]


def test_429_on_the_index_makes_no_more_requests(tmp_path):
    source, session, _time = make_source({INDEX_2026: FakeResponse(429)})
    store = make_store(tmp_path)
    summary = import_disclosures(source, store, NOW)
    assert session.urls() == [INDEX_2026] and summary.blocked and not store.path.exists()


@pytest.mark.parametrize("failure", [FakeResponse(500), requests.ConnectionError("down"), FakeResponse(302),
                                     FakeResponse(content=b"not a pdf")])
def test_a_failed_pdf_stores_nothing_for_it_and_the_next_import_fetches_it(tmp_path, failure):
    source, session, _time = make_source()
    session.replies[pdf_url(CASE)] = [failure, session.replies[pdf_url(CASE)]]
    store = make_store(tmp_path)
    summary = import_disclosures(source, store, NOW)
    assert session.urls() == INDEXES + ALL_PDFS  # the run goes on after a non-blocking error
    assert set(statuses(store)) == {HERN, PAPER_ID} and len(summary.errors) == 1 and not summary.blocked
    session.calls.clear()
    summary = import_disclosures(source, store, NOW)
    assert session.urls() == INDEXES + [pdf_url(CASE)]
    assert statuses(store)[CASE] == "parsed" and summary.errors == []


def bad_encoding_zip():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("2025FD.xml", b'<?xml version="1.0" encoding="rot13"?><FinancialDisclosure/>')
    return buffer.getvalue()


@pytest.mark.parametrize("reply", [FakeResponse(content=b"not a zip"), FakeResponse(500), FakeResponse(301),
                                   requests.Timeout("slow"), FakeResponse(content=bad_encoding_zip())])
def test_a_bad_previous_year_index_stops_nothing(tmp_path, reply):
    source, session, _time = make_source({INDEX_2025: reply})
    store = make_store(tmp_path)
    summary = import_disclosures(source, store, NOW)
    assert session.urls() == INDEXES + ALL_PDFS and len(summary.errors) == 1
    assert summary.errors[0].startswith("index 2025: ") and len(statuses(store)) == 3


def test_a_bad_current_year_index_is_reported_and_the_previous_year_still_runs(tmp_path):
    index = index_zip(2025, member("111", "11/20/2026"))
    source, session, _time = make_source({INDEX_2026: FakeResponse(content=b"PK broken"),
                                          INDEX_2025: FakeResponse(content=index),
                                          pdf_url("111", 2025): FakeResponse(content=b"")})
    summary = import_disclosures(source, make_store(tmp_path), NOW)
    assert session.urls() == INDEXES + [pdf_url("111", 2025)]
    assert summary.errors[0] == "index 2026: 2026FD.zip: BadZipFile"


def test_requests_in_an_import_start_at_least_a_second_apart(tmp_path):
    source, session, time = make_source()
    import_disclosures(source, make_store(tmp_path), NOW)
    starts = [call["at"] for call in session.calls]
    assert len(starts) == 5 and all(b - a >= 1.0 for a, b in itertools.pairwise(starts))
    assert time.sleeps == [1.0] * 4


@pytest.mark.parametrize("bad", ["X Corp (XC) [ST] X 1/2/2026 1/5/2026 $1,001 - $15,000",
                                 "X Corp (XC) [ST] P 1/32/2026 1/5/2026 $1,001 - $15,000",
                                 "X Corp (XC) [ST] P 1/2/2026 1/5/2026 $1,001"])
def test_a_parse_error_filing_is_stored_with_no_rows_and_never_fetched_again(tmp_path, bad):
    good = "A Corp (AA) [ST] P 1/2/2026 1/5/2026 $1,001 - $15,000\nFiling Status: New\n"
    source = TextSource({"1": HEADER + good + bad + "\nFiling Status: New\n" + END, "2": HEADER + good + END})
    store = make_store(tmp_path)
    summary = import_disclosures(source, store, NOW)
    assert summary.new_filings == {"parsed": 1, "paper": 0, "parse_error": 1}
    assert statuses(store) == {"1": "parse_error", "2": "parsed"}
    assert [row[1] for row in rows(store, "transactions")] == ["2"]
    source.texts["1"] = HEADER + good + END
    assert import_disclosures(source, store, NOW).new_filings["parsed"] == 0


# --- The store ---

def test_the_default_store_is_data_congress_db():
    assert store_module.DEFAULT_PATH == store_module.Path(__file__).resolve().parent.parent / "data" / "congress.db"


def test_reading_creates_no_file_and_the_first_write_creates_the_folder(tmp_path):
    store = make_store(tmp_path)
    assert store.filing("house_clerk", HERN) is None and store.newest_transactions() == []
    assert not (tmp_path / "store").exists()
    filing = Filing("house_clerk", "1", "house", "Jane", "Doe", None, "CA01", date(2026, 11, 20), 2026)
    assert store.add(filing, FilingResult("paper"), NOW.isoformat()) is True
    assert store.add(filing, FilingResult("parsed"), "later") is False
    assert store.filing("house_clerk", "1") == filing
    assert rows(store, "filings")[0][-2:] == ("paper", NOW.isoformat())


def test_an_empty_file_is_an_empty_store_and_a_non_sqlite_file_raises(tmp_path):
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert CongressStore(empty).filing("house_clerk", "1") is None
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"this is not a database at all, just text" * 10)
    with pytest.raises(sqlite3.DatabaseError):
        CongressStore(garbage).filing("house_clerk", "1")


def test_a_database_with_other_tables_is_refused(tmp_path):
    season = tmp_path / "season.db"
    with closing(sqlite3.connect(season)) as conn:
        conn.execute("CREATE TABLE ledger (id INTEGER)")
    with pytest.raises(CongressDataError, match="not a congress store"):
        CongressStore(season).filing("house_clerk", "1")
    with closing(sqlite3.connect(season)) as conn:
        assert [r[0] for r in conn.execute("SELECT name FROM sqlite_master")] == ["ledger"]


def test_a_failed_write_leaves_no_filing_without_its_rows(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    filing = Filing("house_clerk", "1", "house", "Jane", "Doe", None, "CA01", date(2026, 11, 20), 2026)
    result = parse_ptr(HEADER + "A Corp (AA) [ST] P 1/2/2026 1/5/2026 $1,001 - $15,000\nFiling Status: New\n" + END)
    broken = result.transactions[0].__class__(**{**result.transactions[0].__dict__, "asset_name": None})
    with pytest.raises(sqlite3.IntegrityError):
        store.add(filing, FilingResult("parsed", (broken,)), NOW.isoformat())
    assert rows(store, "filings") == [] and store.filing("house_clerk", "1") is None


# --- The script ---

def test_the_script_prints_the_summary_and_newest_rows_then_nothing_new(tmp_path):
    db = tmp_path / "scratch" / "congress.db"
    source, _session, _time = make_source()
    lines = []
    code = import_congress.main(["--db", str(db), "--limit", "3"], lines.append, source, lambda: NOW)
    assert code == 0
    assert lines[0] == ("import house_clerk: fetched 3 PDFs; new filings: 2 parsed, 1 paper, 0 parse_error;"
                        " 13 new transactions; 0 conflicts; 0 errors")
    assert lines[1] == "newest stored transactions (10):"
    assert lines[2] == "  Kevin Hern (OK01) ROK partial_sale traded 2026-11-17 filed 2026-11-24 $50,001-$100,000"
    assert "  Kevin Hern (OK01) ACLLY sale traded 2026-11-10 filed 2026-11-24 $1,001-$15,000" in lines
    assert len(lines) == 12
    lines.clear()
    assert import_congress.main(["--db", str(db), "--limit", "3"], lines.append, source, lambda: NOW) == 0
    assert lines[0].startswith("import house_clerk: fetched 0 PDFs; new filings: 0 parsed, 0 paper, 0 parse_error;"
                               " 0 new transactions;")


def test_the_script_reports_errors_and_refuses_a_season_database(tmp_path):
    source, _session, _time = make_source({pdf_url(CASE): FakeResponse(429)})
    lines = []
    assert import_congress.main(["--db", str(tmp_path / "c.db")], lines.append, source, lambda: NOW) == 1
    assert lines[0].endswith("1 errors; blocked") and lines[1] == f"  error: {CASE}: blocked: {CASE}.pdf: HTTP 429"
    season = tmp_path / "season.db"
    with closing(sqlite3.connect(season)) as conn:
        conn.execute("CREATE TABLE ledger (id INTEGER)")
    lines.clear()
    source, session, _time = make_source()
    assert import_congress.main(["--db", str(season)], lines.append, source, lambda: NOW) == 2
    assert lines == [f"error: {season} holds other tables: not a congress store"] and session.calls == []


def test_the_script_requires_db_and_a_non_negative_limit(capsys):
    with pytest.raises(SystemExit):
        import_congress.parse_args([])
    for bad in ("-1", "abc"):
        with pytest.raises(SystemExit):
            import_congress.parse_args(["--db", "x", "--limit", bad])
    assert "must be a whole number, 0 or more" in capsys.readouterr().err
    assert import_congress.parse_args(["--db", "x", "--limit", "0"]).limit == 0


def test_the_script_shows_an_over_amount_and_a_missing_ticker(tmp_path):
    source = TextSource({"1": HEADER + "Big Fund LP [HN] E 1/2/2026 1/5/2026 Over $50,000,000\nFiling Status: New\n"
                         + END})
    lines = []
    assert import_congress.main(["--db", str(tmp_path / "c.db")], lines.append, source, lambda: NOW) == 0
    assert lines[-1] == "  Jane Doe (CA01) - exchange traded 2026-01-02 filed 2026-11-20 over $50,000,000"
