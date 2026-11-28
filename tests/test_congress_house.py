import io
import itertools
import logging
import zipfile
from dataclasses import replace
from datetime import date

import pytest
import requests

from marketdata.congress import house
from marketdata.congress.base import (
    USER_AGENT,
    Blocked,
    CongressDataError,
    Filing,
    FilingResult,
    Transaction,
)
from marketdata.congress.house import parse_index, parse_ptr, pdf_text
from tests.congress_fakes import (
    CASE,
    HERN,
    INDEX_2026,
    PAPER_ID,
    FakeResponse,
    fixture,
    index_zip,
    make_source,
    member,
    pdf_url,
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test made a real HTTP request")
    monkeypatch.setattr(requests.Session, "request", refuse)


def filing(doc_id=HERN, year=2026):
    return Filing(source="house_clerk", doc_id=doc_id, chamber="house", first_name="Kevin", last_name="Hern",
                  suffix=None, state_district="OK01", filing_date=date(2026, 11, 24), year=year)


def row(number, owner, asset, ticker, code, kind, traded, low, high, description=None):
    return Transaction(row_number=number, owner=owner, asset_name=asset, ticker=ticker, asset_type=code,
                       transaction_type=kind, transaction_date=traded, notification_date=date(2026, 11, 19),
                       amount_low=low, amount_high=high, filing_status="New", description=description)


D = date
HERN_ROWS = [
    row(1, "JT", "ACCELLERON INDS U/ADR", "ACLLY", "ST", "sale", D(2026, 11, 10), 1001, 15000),
    row(2, "JT", "ASML Holding N.V. - New York Registry Shares", "ASML", "ST", "partial_sale", D(2026, 11, 9),
        15001, 50000),
    row(3, "JT", "Cummins Inc. Common Stock", "CMI", "ST", "partial_sale", D(2026, 11, 16), 15001, 50000),
    row(4, None, "Eaton Corporation, PLC Ordinary Shares", "ETN", "ST", "partial_sale", D(2026, 11, 10),
        15001, 50000),
    row(5, "JT", "Intel Corporation - Common Stock", "INTC", "ST", "partial_sale", D(2026, 11, 9), 15001, 50000),
    row(6, "JT", "MARSHALL CNTY OKLA EDL FACS AUTH EDL 05.00000% 09/01/2031", None, "GS", "purchase",
        D(2026, 11, 6), 15001, 50000),
    row(7, "JT", "Phillips 66 Common Stock", "PSX", "ST", "partial_sale", D(2026, 11, 10), 15001, 50000),
    row(8, "JT", "Rockwell Automation, Inc. Common Stock", "ROK", "ST", "partial_sale", D(2026, 11, 17),
        50001, 100000),
    row(9, "JT", "Rockwell Automation, Inc. Common Stock", "ROK", "ST", "partial_sale", D(2026, 11, 17),
        50001, 100000),
    row(10, "JT", "Rockwell Automation, Inc. Common Stock", "ROK", "ST", "partial_sale", D(2026, 11, 16),
        100001, 250000),
    row(11, "JT", "ROYAL BK CDA MTN ZERO CPN 0.00000% 01/10/2031", None, "CS", "sale", D(2026, 10, 27),
        250001, 500000, description="Royal Bank of Canada Note"),
    row(12, None, "Seagate Technology Holdings PLC - Ordinary Shares", "STX", "ST", "partial_sale",
        D(2026, 11, 10), 15001, 50000),
]

HEADER = "ID Owner Asset Transaction\nType\nDate Notification\nDate\nAmount Cap.\nGains >\n$200?\n"
END = "* For the complete list of asset type abbreviations, please visit https://fd.house.gov/x.aspx.\n"


def ptr(body):
    return "Periodic Transaction Report\nName: Hon. Jane Doe\n" + HEADER + body + END


# --- PTR parsing on the saved PDFs ---

def test_hern_gives_the_12_rows_with_the_identical_rok_rows_kept_apart():
    result = parse_ptr(pdf_text(fixture(f"{HERN}.pdf")))
    assert result.status == "parsed"
    assert list(result.transactions) == HERN_ROWS
    assert replace(result.transactions[8], row_number=8) == result.transactions[7]  # identical but two trades


def test_case_gives_the_one_aapl_purchase():
    result = parse_ptr(pdf_text(fixture(f"{CASE}.pdf")))
    assert result == FilingResult("parsed", (Transaction(
        row_number=1, owner="SP", asset_name="Apple Inc. - Common Stock", ticker="AAPL", asset_type="ST",
        transaction_type="purchase", transaction_date=date(2026, 11, 16), notification_date=date(2026, 11, 21),
        amount_low=1001, amount_high=15000, filing_status="New",
        description="Automatic stock dividend reinvestment"),))


def test_the_scanned_paper_filing_is_paper():
    assert parse_ptr(pdf_text(fixture(f"{PAPER_ID}.pdf"))) == FilingResult("paper")


@pytest.mark.parametrize("text", ["", "  \n \n", "\n\n"])
def test_empty_text_is_paper(text):
    assert parse_ptr(text) == FilingResult("paper")


def test_an_unreadable_pdf_is_an_error():
    with pytest.raises(CongressDataError, match="unreadable PDF"):
        pdf_text(b"<html>not a pdf</html>")


# --- PTR parsing on text ---
# pdf_text puts a blank line between a row's label lines and the next row (the
# vertical gap in the PDF), so the text below does too.

def test_pdf_text_puts_a_blank_line_at_each_block_gap():
    lines = pdf_text(fixture(f"{CASE}.pdf")).splitlines()
    row = lines.index("SP Apple Inc. - Common Stock (AAPL)")
    assert lines[row:row + 4] == ["SP Apple Inc. - Common Stock (AAPL)", "[ST]",
                                  "P 11/16/2026 11/21/2026 $1,001 - $15,000", ""]
    assert lines[row + 4].endswith(": New") and lines[row + 5].endswith(": Automatic stock dividend reinvestment")


def test_wrapped_name_and_amount_over_amount_partial_sale_and_labels():
    text = ptr("JT Rockwell Automation, Inc. Common\nStock (ROK) [ST]\nS (partial) 11/17/2026 11/19/2026 $50,001 -\n"
               "$100,000\n\nFiling Status: New\nSubholding Of: Family Trust\n\n"
               "Big Fund LP [HN]\nE 1/2/2026 1/5/2026 Over $50,000,000\n\nFiling Status: Amended\n"
               "Description: one\nComments: two\n")
    first, second = parse_ptr(text).transactions
    assert (first.asset_name, first.ticker, first.transaction_type) == ("Rockwell Automation, Inc. Common Stock",
                                                                         "ROK", "partial_sale")
    assert (first.amount_low, first.amount_high, first.description) == (50001, 100000, None)
    assert (second.owner, second.ticker, second.asset_type, second.transaction_type) == (None, None, "HN",
                                                                                         "exchange")
    assert (second.amount_low, second.amount_high) == (50000001, None)
    assert (second.transaction_date, second.notification_date) == (date(2026, 1, 2), date(2026, 1, 5))
    assert (second.filing_status, second.description, second.row_number) == ("Amended", "one", 2)


def test_the_masked_bold_labels_are_read():
    masked = "F\x00\x00\x00\x00\x00 S\x00\x00\x00\x00\x00: New\nD\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00: Note\n"
    (only,) = parse_ptr(ptr("SP Apple Inc. (AAPL) [ST] P 11/16/2026 11/21/2026 $1,001 - $15,000\n\n" + masked)
                        ).transactions
    assert (only.filing_status, only.description, only.owner) == ("New", "Note", "SP")


def test_a_row_split_by_a_page_break_and_repeated_headers():
    text = ptr("Norwegian Cruise Line Holdings P 10/20/2026 11/09/2026 $1,001 - $15,000\n\nFiling ID #20035788\n"
               + HEADER + "Ltd. Ordinary Shares (NCLH) [ST]\n\nFiling Status: New\nLocation: US\n")
    (only,) = parse_ptr(text).transactions
    name = "Norwegian Cruise Line Holdings Ltd. Ordinary Shares"
    assert (only.asset_name, only.ticker, only.transaction_type) == (name, "NCLH", "purchase")


def test_a_row_split_by_a_page_break_with_a_wrapped_amount():
    text = ptr("Lamar Advertising Company - Class A S (partial) 08/19/2026 09/04/2026 $15,001 -\n\n"
               "Filing ID #20035390\n" + HEADER + "Common Stock (LAMR) [ST] $50,000\n\nFiling Status: New\n")
    (only,) = parse_ptr(text).transactions
    assert (only.asset_name, only.ticker) == ("Lamar Advertising Company - Class A Common Stock", "LAMR")
    assert (only.transaction_type, only.amount_low, only.amount_high) == ("partial_sale", 15001, 50000)


def test_the_id_column_is_not_part_of_the_owner_or_the_asset():
    text = ptr("2000134514 SP Pfizer, Inc. Common Stock (PFE) [ST]\nS 03/10/2025 04/11/2025 $15,001 -\n$50,000\n\n"
               "Filing Status: Amended\n\n2000164032 Strategy Inc - Variable Rate Series\nA Preferred Stock\n"
               "(STRC) [ST]\nP 06/05/2026 07/02/2026 $15,001 - $50,000\n\nFiling Status: Amended\n")
    first, second = parse_ptr(text).transactions
    assert (first.owner, first.asset_name, first.ticker) == ("SP", "Pfizer, Inc. Common Stock", "PFE")
    assert (second.owner, second.asset_name) == (None, "Strategy Inc - Variable Rate Series A Preferred Stock")


def test_a_wrapped_description_continues_inside_its_block():
    text = ptr("JT Montego [OI] S 07/10/2025 11/01/2025 $15,001 -\n$50,000\n\nFiling Status: New\n"
               "Description: The land we owned was sold. We owned a small\npercentage in this fund.\n\n"
               "JT Apple Inc. (AAPL) [ST] P 07/11/2025 11/01/2025 $1,001 - $15,000\n\nFiling Status: New\n")
    first, second = parse_ptr(text).transactions
    assert first.description == "The land we owned was sold. We owned a small percentage in this fund."
    assert (second.owner, second.asset_name, second.ticker) == ("JT", "Apple Inc.", "AAPL")


def test_a_long_complete_description_does_not_swallow_the_next_rows_first_line():
    long = "Exchange of Thermon Group Holdings, Inc. (THR) for Ceco Environmental Corp (CECO) following merger."
    text = ptr("Thermon Group Holdings, Inc. (THR) [ST]\nE 09/29/2026 10/09/2026 $1,001 - $15,000\n\n"
               f"Filing Status: New\nDescription: {long}\n\n"
               "SP Ultragenyx Pharmaceutical Inc. -\nCommon Stock (RARE) [ST]\nP 09/29/2026 10/09/2026 $1,001 - $15,000\n\n"
               "Filing Status: New\n")
    first, second = parse_ptr(text).transactions
    assert first.description == long
    assert (second.owner, second.asset_name, second.ticker) == ("SP", "Ultragenyx Pharmaceutical Inc. - Common Stock",
                                                                "RARE")


def test_a_row_inside_a_label_block_is_parse_error_not_a_guess():
    text = ptr("A Corp (AA) [ST] P 1/2/2026 1/5/2026 $1,001 - $15,000\n\nFiling Status: New\nDescription: short\n"
               "SP Ultragenyx Pharmaceutical Inc. -\nCommon Stock (RARE) [ST]\nP 09/29/2026 10/09/2026 $1,001 - $15,000\n")
    assert parse_ptr(text) == FilingResult("parse_error")


PAGE_BREAK = "Filing ID #20034099\n" + HEADER
FIRST_ROW = "SP Rivian Automotive (RIVN) [ST]\nP 02/17/2026 03/17/2026 $1,001 - $15,000\n\nFiling Status: New\n"
COMMENT = "Comments: Spouse received restricted stock units. They can only be sold in trading windows after earnings"


@pytest.mark.parametrize("footer_gap", ["", "\n"])  # a blank line before the page footer changes nothing
def test_a_label_wrapped_across_a_page_break_keeps_its_tail(footer_gap):
    text = ptr(FIRST_ROW + COMMENT + "\n" + footer_gap + PAGE_BREAK + "calls to prevent insider trading.\n\n"
               "SP Pinterest, Inc. Class A Common Stock\n(PINS) [ST]\nS 06/11/2026 06/11/2026 $15,001 -\n$50,000\n"
               "Filing Status: New\nDescription: one\n")
    first, second = parse_ptr(text).transactions
    assert first.description is None and second.description == "one"
    assert (second.owner, second.asset_name, second.ticker) == ("SP", "Pinterest, Inc. Class A Common Stock", "PINS")


def test_a_description_tail_after_a_page_break_then_a_row():
    text = ptr(FIRST_ROW.replace("Filing Status: New\n", "Filing Status: New\nDescription: a long one that wraps\n")
               + PAGE_BREAK + "onto the next page.\n\nSP B Corp (BB) [ST] P 1/2/2026 1/5/2026 $1,001 - $15,000\n\n"
               "Filing Status: New\n")
    first, second = parse_ptr(text).transactions
    assert first.description == "a long one that wraps onto the next page."
    assert (second.owner, second.asset_name) == ("SP", "B Corp")


@pytest.mark.parametrize("next_row", [
    "SP Pinterest, Inc. Class A Common Stock\n(PINS) [ST]\nS 06/11/2026 06/11/2026 $1,001 - $15,000\n",
    "SP Pinterest, Inc. Class A Common Stock (PINS) [ST] S 06/11/2026 06/11/2026 $1,001 - $15,000\n",
])
def test_a_row_that_starts_a_page_right_after_a_label_is_a_row(next_row):
    text = ptr(FIRST_ROW + "Description: complete.\n" + PAGE_BREAK + next_row + "\nFiling Status: New\n")
    first, second = parse_ptr(text).transactions
    assert first.description == "complete."
    assert (second.owner, second.ticker) == ("SP", "PINS")


def test_a_block_after_a_page_break_that_could_be_either_is_parse_error():
    text = ptr(FIRST_ROW + "Description: complete.\n" + PAGE_BREAK + "SP Odd Holding S 06/11/2026 06/11/2026 $1,001 -"
               " $15,000\n\nmore name [ST]\n\nFiling Status: New\n")
    assert parse_ptr(text) == FilingResult("parse_error")


def test_a_short_description_does_not_swallow_the_next_row():
    text = ptr("A Corp (AA) [ST] P 1/2/2026 1/5/2026 $1,001 - $15,000\n\nFiling Status: New\nDescription: short\n\n"
               "Mercato Partners Traverse IV QP, LP\n(GLAS Funds, LP) [HN]\nS 1/2/2026 1/5/2026 $1,001 - $15,000\n\n"
               "Filing Status: New\n")
    first, second = parse_ptr(text).transactions
    assert first.description == "short"
    assert (second.asset_name, second.ticker) == ("Mercato Partners Traverse IV QP, LP (GLAS Funds, LP)", None)


@pytest.mark.parametrize("bad_row", [
    "X Corp (XC) [ST] X 11/16/2026 11/21/2026 $1,001 - $15,000",  # unknown type
    "X Corp (XC) [ST] P 11/31/2026 11/21/2026 $1,001 - $15,000",  # not a real date
    "X Corp (XC) [ST] P 11/16/26 11/21/2026 $1,001 - $15,000",  # two-digit year
    "X Corp (XC) [ST] P 11/16/2026 11/21/2026 $344.99",  # not a range
    "X Corp (XC) [ST] P 11/16/2026 11/21/2026 $15,000 - $1,001",  # reversed range
    "X Corp (XC) [ST] P 11/16/2026 11/21/2026 Spouse/DC Over $1,000,000",  # not $X - $Y or Over $X
    "X Corp (XC) [ST] P 11/16/2026 11/21/2026 Over $1,000,000,000,000,000",  # too many digits to store
    "X Corp (XC) P 11/16/2026 11/21/2026 $1,001 - $15,000",  # no asset code
])
def test_one_bad_row_makes_the_whole_filing_parse_error(bad_row):
    good = "A Corp (AA) [ST] P 1/2/2026 1/5/2026 $1,001 - $15,000\n\nFiling Status: New\n\n"
    assert parse_ptr(ptr(good + bad_row + "\n\nFiling Status: New\n")) == FilingResult("parse_error")


def test_text_without_a_table_or_a_filing_status_is_parse_error():
    assert parse_ptr("some text that is not a PTR") == FilingResult("parse_error")
    assert parse_ptr(ptr("A Corp (AA) [ST] P 1/2/2026 1/5/2026 $1,001 - $15,000\n")) == FilingResult("parse_error")


def test_a_lone_surrogate_in_pdf_text_is_made_storable(monkeypatch):
    class Page:
        def extract_text(self, visitor_text):
            visitor_text("bad \ud800 text", [1, 0, 0, 1, 0, 0], [1, 0, 0, 1, 72, 700], None, 10)
            return ""

    class Reader:
        def __init__(self, stream):
            self.pages = [Page()]

    monkeypatch.setattr(house.pypdf, "PdfReader", Reader)
    assert pdf_text(b"%PDF") == "bad \\ud800 text"


# --- Index parsing ---

def test_the_index_gives_only_valid_p_rows_and_warns_on_bad_ones(caplog):
    with caplog.at_level(logging.WARNING, logger="marketdata.congress.house"):
        filings = parse_index(fixture("2026FD.zip"), 2026)
    assert [f.doc_id for f in filings] == ["20034201", HERN, CASE, PAPER_ID]
    assert filings[1] == filing()
    assert filings[3].first_name == 'Charles J. "Chuck"' and filings[3].filing_date == date(2026, 11, 10)
    assert "20036848 with a bad FilingDate '11/31/2026'" in caplog.text
    assert "bad DocID '2003690B'" in caplog.text


def test_an_index_row_with_no_last_name_is_skipped(caplog):
    content = index_zip(2025, member("111", "1/2/2025", last="") + member("222", "1/2/2025"))
    with caplog.at_level(logging.WARNING, logger="marketdata.congress.house"):
        assert [f.doc_id for f in parse_index(content, 2025)] == ["222"]
    assert "111 with no Last name" in caplog.text


@pytest.mark.parametrize("content", [b"not a zip", index_zip(2024), b""])
def test_a_bad_zip_or_a_missing_member_is_an_error(content):
    with pytest.raises(CongressDataError):
        parse_index(content, 2025)


def test_bad_xml_or_another_root_is_an_error():
    for xml in (b"<FinancialDisclosure><Member>", b"<Other/>",
                b'<?xml version="1.0" encoding="nope"?><FinancialDisclosure/>',
                b'<?xml version="1.0" encoding="rot13"?><FinancialDisclosure/>'):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("2025FD.xml", xml)
        with pytest.raises(CongressDataError):
            parse_index(buffer.getvalue(), 2025)


def test_an_index_over_the_cap_is_an_error_and_never_parsed(monkeypatch):
    monkeypatch.setattr(house, "MAX_INDEX", 100)
    monkeypatch.setattr(house.ET, "fromstring", lambda *a: pytest.fail("parsed an over-cap index"))
    with pytest.raises(CongressDataError, match="over 100 bytes"):
        parse_index(fixture("2026FD.zip"), 2026)


# --- The client ---

def test_only_the_two_house_urls():
    assert house.INDEX_URL.format(year=2026) == \
        "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2026FD.zip"
    assert house.PTR_URL.format(year=2026, doc_id="1") == \
        "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/1.pdf"


def test_every_request_has_the_honest_user_agent_no_redirects_a_timeout_and_spacing():
    source, session, time = make_source()
    source.filings(2026)
    for doc_id in (HERN, CASE, PAPER_ID):
        source.transactions(filing(doc_id))
    assert USER_AGENT == "Market2027/1.0 (personal research)"
    assert session.urls() == [INDEX_2026, pdf_url(HERN), pdf_url(CASE), pdf_url(PAPER_ID)]
    for call in session.calls:
        assert call["headers"] == {"User-Agent": USER_AGENT}
        assert call["allow_redirects"] is False and call["timeout"] == house.TIMEOUT and call["stream"] is True
    starts = [call["at"] for call in session.calls]
    assert all(later - earlier >= 1.0 for earlier, later in itertools.pairwise(starts))
    assert time.sleeps == [1.0, 1.0, 1.0]


@pytest.mark.parametrize("status", [429, 403])
def test_429_or_403_is_blocked(status):
    source, _session, _time = make_source({INDEX_2026: FakeResponse(status)})
    with pytest.raises(Blocked):
        source.filings(2026)


@pytest.mark.parametrize("reply", [FakeResponse(301), FakeResponse(302), FakeResponse(500), FakeResponse(404),
                                   requests.ConnectionError("down"), requests.Timeout("slow")])
def test_a_redirect_another_status_or_a_network_error_is_an_error(reply):
    source, _session, _time = make_source({pdf_url(HERN): reply})
    with pytest.raises(CongressDataError) as raised:
        source.transactions(filing())
    assert not isinstance(raised.value, Blocked)


def test_a_reply_over_the_cap_is_an_error_and_never_parsed(monkeypatch):
    monkeypatch.setattr(house, "MAX_REPLY", 1000)
    monkeypatch.setattr(house, "pdf_text", lambda content: pytest.fail("parsed an over-cap reply"))
    reply = FakeResponse(content=b"x" * 1001)
    source, _session, _time = make_source({pdf_url(HERN): reply})
    with pytest.raises(CongressDataError, match="reply over 1000 bytes"):
        source.transactions(filing())
    assert reply.closed


def test_an_error_while_reading_the_body_is_an_error():
    class Broken(FakeResponse):
        def iter_content(self, chunk_size):
            raise requests.exceptions.ChunkedEncodingError("cut")
    source, _session, _time = make_source({pdf_url(HERN): Broken()})
    with pytest.raises(CongressDataError, match="ChunkedEncodingError"):
        source.transactions(filing())


@pytest.mark.parametrize("doc_id", ["2003690B", "", "12/../1", "١٢٣", None, 123])
def test_a_bad_doc_id_makes_no_request(doc_id):
    source, session, _time = make_source()
    with pytest.raises(CongressDataError, match="bad doc_id"):
        source.transactions(filing(doc_id))
    assert session.calls == []


@pytest.mark.parametrize("year", [26, 20260, "2026", True, 2026.0, None])
def test_a_bad_year_makes_no_request(year):
    source, session, _time = make_source()
    with pytest.raises(CongressDataError, match="bad year"):
        source.filings(year)
    with pytest.raises(CongressDataError, match="bad year"):
        source.transactions(filing(year=year))
    assert session.calls == []
