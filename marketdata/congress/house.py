"""House Clerk periodic transaction reports (PTRs). GET only, two URL shapes.

The only code that talks to disclosures-clerk.house.gov. The site has no
robots.txt and publishes no rate limit, so the client is conservative: the fixed
honest User-Agent from base.py, at least 1.0 s between request starts, a timeout
on every request, no retry and no redirects (a 3xx is an error). HTTP 429 or 403
raises Blocked, and the importer makes no more requests in that run. Any other
non-2xx status, a network error, a reply over 20 MB, a bad zip, an index over
50 MB, bad XML or an unreadable PDF raises CongressDataError. Reports may not be
used for a commercial purpose (5 U.S.C. app. 105(c)). See docs/CONGRESS-DATA.md.
"""
import io
import logging
import re
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import datetime

import pypdf
import requests

from marketdata.congress.base import (
    PAPER,
    PARSE_ERROR,
    PARSED,
    USER_AGENT,
    Blocked,
    CongressDataError,
    Filing,
    FilingResult,
    Transaction,
)

log = logging.getLogger(__name__)

SOURCE = "house_clerk"
INDEX_URL = "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
PTR_URL = "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc_id}.pdf"
TIMEOUT = 60  # seconds per HTTP call
MIN_GAP = 1.0  # seconds between request starts
MAX_REPLY = 20 * 1024 * 1024  # bytes
MAX_INDEX = 50 * 1024 * 1024  # bytes of extracted index XML
CHUNK = 64 * 1024

TRANSACTION_TYPES = {"P": "purchase", "S": "sale", "S (partial)": "partial_sale", "E": "exchange"}

# The PTR table: a header (repeated on every page), rows, then this footnote.
HEADER_START = "ID Owner Asset Transaction"
HEADER_END = "$200?"
TABLE_END = "* For the complete list of asset type abbreviations"
FILING_ID = re.compile(r"Filing ID #\d+")
# pdf_text writes a blank line where the next text line starts more than this many
# points below the last one. In the PTRs a wrapped line is about 11 to 13 points
# below, and the next row starts about 26 points below its last label line.
BLOCK_GAP = 20

DATE = re.compile(r"\d{1,2}/\d{1,2}/\d{4}")
MONEY = r"\$(\d{1,3}(?:,\d{3}){0,4})"  # at most $999 trillion: fits SQLite's integers
RANGE = re.compile(rf"{MONEY}\s*-\s*{MONEY}")
OVER = re.compile(rf"Over {MONEY}")
ASSET_CODE = re.compile(r"\[[A-Z0-9]{2}\]")
# Type, two dates and the amount. Usually after the asset code, but a row split by a
# page break can put them in the middle of the asset name.
TRADE = re.compile(r"(?<!\S)(?P<type>S \(partial\)|\S+)\s+(?P<tx>\d+/\d+/\d+)\s+(?P<notif>\d+/\d+/\d+)\s+"
                   r"(?P<amount>Over \S+|\$\S+\s+-\s+\$\S+|\S+\s+-|\S+)(?!\S)")
# The high half of an amount that a page break separated from its low half.
AMOUNT_TAIL = re.compile(r"(?P<rest>.*\])\s+(?P<high>\$\S+)")
# The optional ID column (a 10-digit number some filers fill in), the owner, the asset and its code.
ASSET = re.compile(r"(?:\d{9,} )?(?:(?P<owner>SP|JT|DC) )?(?P<asset>.*)\[(?P<code>[A-Z0-9]{2})\]")
TICKER = re.compile(r"\((?P<ticker>[A-Z0-9][A-Z0-9.\-]{0,11})\)$")


def _label(words):
    """A label as plain text or as the PDFs' broken bold font: each word's first letter, then NULs."""
    plain = " ".join(words)
    masked = " ".join(word[0] + "\x00" * (len(word) - 1) for word in words)
    return f"(?:{re.escape(plain)}|{re.escape(masked)})"


LABELS = {"filing_status": ("Filing", "Status"), "subholding_of": ("Subholding", "Of"),
          "description": ("Description",), "comments": ("Comments",), "location": ("Location",)}
LABEL = re.compile("(?:" + "|".join(f"(?P<{key}>{_label(words)})" for key, words in LABELS.items())
                   + r"):\s*(?P<value>.*)")


class _ParseError(Exception):
    pass


class HouseClerkSource:
    name = SOURCE

    def __init__(self, session=None, sleep=time.sleep, monotonic=time.monotonic):
        self._session = session or requests.Session()
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_start = None

    def filings(self, year):
        """The PTRs (FilingType P) in the year's index."""
        _check_year(year)
        return parse_index(self._get(INDEX_URL.format(year=year)), year)

    def transactions(self, filing):
        _check_year(filing.year)
        _check_doc_id(filing.doc_id)
        content = self._get(PTR_URL.format(year=filing.year, doc_id=filing.doc_id))
        return parse_ptr(pdf_text(content), filing.doc_id)

    def _get(self, url):
        """The body of one spaced GET, at most MAX_REPLY bytes."""
        if self._last_start is not None:
            gap = self._monotonic() - self._last_start
            if gap < MIN_GAP:
                self._sleep(MIN_GAP - gap)
        self._last_start = self._monotonic()
        name = url.rsplit("/", 1)[-1]
        try:
            response = self._session.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT,
                                         allow_redirects=False, stream=True)
        except (requests.RequestException, OSError, ValueError) as exc:
            log.warning("House Clerk request for %s failed: %s", name, type(exc).__name__)
            raise CongressDataError(f"{name}: {type(exc).__name__}") from None
        try:
            if response.status_code in (429, 403):
                log.warning("House Clerk returned HTTP %s for %s: rate-limited or blocked, stopping this run",
                            response.status_code, name)
                raise Blocked(f"{name}: HTTP {response.status_code}")
            if not 200 <= response.status_code < 300:
                log.warning("House Clerk returned HTTP %s for %s", response.status_code, name)
                raise CongressDataError(f"{name}: HTTP {response.status_code}")
            body = bytearray()
            for chunk in response.iter_content(CHUNK):
                body += chunk
                if len(body) > MAX_REPLY:
                    raise CongressDataError(f"{name}: reply over {MAX_REPLY} bytes")
            return bytes(body)
        except (requests.RequestException, OSError, ValueError) as exc:
            log.warning("House Clerk reply for %s failed: %s", name, type(exc).__name__)
            raise CongressDataError(f"{name}: {type(exc).__name__}") from None
        finally:
            response.close()


def _check_year(year):
    if isinstance(year, bool) or not isinstance(year, int) or not 1000 <= year <= 9999:
        raise CongressDataError(f"bad year {year!r}")


def _check_doc_id(doc_id):
    if not isinstance(doc_id, str) or not re.fullmatch(r"[0-9]+", doc_id):
        raise CongressDataError(f"bad doc_id {doc_id!r}")


def _us_date(text):
    """A real M/D/YYYY date, else None."""
    if not DATE.fullmatch(text):
        return None
    try:
        return datetime.strptime(text, "%m/%d/%Y").date()
    except ValueError:
        return None


def parse_index(content, year):
    """The `P` rows of a {year}FD.zip as Filings. Bad rows are skipped with a warning."""
    member = f"{year}FD.xml"
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if archive.getinfo(member).file_size > MAX_INDEX:
                raise CongressDataError(f"{member} is over {MAX_INDEX} bytes")
            with archive.open(member) as handle:
                xml = handle.read(MAX_INDEX + 1)
    except (zipfile.BadZipFile, KeyError, OSError, EOFError, RuntimeError, NotImplementedError, ValueError,
            zlib.error) as exc:
        # KeyError: no {year}FD.xml; RuntimeError: encrypted; NotImplementedError: unknown compression.
        raise CongressDataError(f"{year}FD.zip: {type(exc).__name__}") from None
    if len(xml) > MAX_INDEX:
        raise CongressDataError(f"{member} is over {MAX_INDEX} bytes")
    try:
        root = ET.fromstring(xml)
    except (ET.ParseError, ValueError, LookupError) as exc:  # LookupError: an unknown declared encoding
        raise CongressDataError(f"{member}: {type(exc).__name__}") from None
    if root.tag != "FinancialDisclosure":
        raise CongressDataError(f"{member}: root is not FinancialDisclosure")
    filings = []
    for row in root.findall("Member"):
        fields = {child.tag: (child.text or "").strip() for child in row}
        if fields.get("FilingType") != "P":
            continue
        doc_id = fields.get("DocID", "")
        filing_date = _us_date(fields.get("FilingDate", ""))
        if not re.fullmatch(r"[0-9]+", doc_id):
            log.warning("House index %s: skipping a P row with a bad DocID %r", year, doc_id)
            continue
        if filing_date is None:
            log.warning("House index %s: skipping DocID %s with a bad FilingDate %r", year, doc_id,
                        fields.get("FilingDate", ""))
            continue
        if not fields.get("Last"):
            log.warning("House index %s: skipping DocID %s with no Last name", year, doc_id)
            continue
        filings.append(Filing(source=SOURCE, doc_id=doc_id, chamber="house", first_name=fields.get("First", ""),
                              last_name=fields["Last"], suffix=fields.get("Suffix") or None,
                              state_district=fields.get("StateDst", ""), filing_date=filing_date, year=year))
    return filings


def pdf_text(content):
    """The text of every page of a PDF, made encodable. Raises CongressDataError when unreadable.

    The lines are pypdf's, in its order, with a blank line wherever the next line
    starts more than BLOCK_GAP points lower on the page: the end of a row's block.
    """
    try:
        reader = pypdf.PdfReader(io.BytesIO(content))
        pages = [_page_lines(page) for page in reader.pages]
    except Exception as exc:  # noqa: BLE001 - pypdf raises many types on a malformed file
        raise CongressDataError(f"unreadable PDF: {type(exc).__name__}") from None
    text = "\n".join("\n".join(lines) for lines in pages)
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _page_lines(page):
    """The page's text lines, a new one each time the baseline moves, with blank lines at block gaps."""
    found = []  # [baseline y, text]

    def visit(text, cm, tm, _font, _size):
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        if found and abs(found[-1][0] - y) < 1:
            found[-1][1] += text
        elif text.strip():
            found.append([y, text])
        elif found:
            found[-1][1] += text

    page.extract_text(visitor_text=visit)
    lines = []
    for number, (y, text) in enumerate(found):
        if number and found[number - 1][0] - y > BLOCK_GAP:
            lines.append("")
        lines.append(" ".join(text.split()))
    return lines


def parse_ptr(text, doc_id="?"):
    """A FilingResult from a PTR's extracted text: parsed, paper (no text) or parse_error."""
    if not text.strip():
        return FilingResult(PAPER)
    try:
        rows = _rows(text)
    except _ParseError as exc:
        log.warning("House PTR %s does not parse: %s", doc_id, exc)
        return FilingResult(PARSE_ERROR)
    return FilingResult(PARSED, tuple(
        Transaction(row_number=number, filing_status=row.pop("filing_status", ""),
                    description=row.pop("description", None), **row)
        for number, row in enumerate(rows, start=1)))


def _rows(text):
    """Row field dicts in table order. Raises _ParseError on any row it cannot read."""
    rows = []
    buffer = []  # lines of the row being read
    labels = []  # the label fields of each row, in step with rows
    open_label = None  # the label the next line continues, until a blank line ends its block
    block_ended = False  # a blank line was seen; it ends the block unless only a page footer follows
    carried = None  # the label open at a page break: the next page's first block may continue it
    pending = []  # that first block's lines, until it ends

    def add_row_line(line):
        nonlocal buffer
        buffer.append(line)
        try:
            row = _row(buffer)
        except _ParseError:
            return  # not complete yet: a wrapped asset name or amount
        rows.append(row)
        labels.append({})
        buffer = []

    def settle_page_break():
        """The first block after a page break: the open label's tail (no asset code) or rows."""
        nonlocal carried, pending
        joined = " ".join(pending)
        if ASSET_CODE.search(joined):
            for line in pending:
                add_row_line(line)
        elif TRADE.search(joined):
            raise _ParseError(f"cannot tell a label's tail from a row after a page break: {joined[:80]!r}")
        elif pending:
            labels[-1][carried] = f"{labels[-1][carried]} {joined}"
        carried, pending = None, []

    seen_table = in_header = False
    for line in (line.strip() for line in text.splitlines()):
        if line.startswith(HEADER_START):
            seen_table = in_header = True
            if open_label and not buffer:
                carried = open_label
            open_label, block_ended = None, False
            continue
        if in_header:
            in_header = line != HEADER_END
            continue
        if not seen_table or FILING_ID.fullmatch(line):
            continue
        label = LABEL.fullmatch(line)
        if carried and line and not label and not line.startswith(TABLE_END):
            pending.append(line)
            continue
        if carried:
            settle_page_break()
        if not line:
            block_ended = True
            continue
        if block_ended:
            open_label, block_ended = None, False
        if line.startswith(TABLE_END):
            break
        if label:
            if buffer:
                rows.append(_row(buffer))
                labels.append({})
                buffer = []
            if not rows:
                raise _ParseError("a label before any row")
            key = next(key for key in LABELS if label.group(key))
            value = label.group("value").strip()
            labels[-1][key] = f"{labels[-1][key]} {value}" if key in labels[-1] else value
            open_label = key
            continue
        if open_label:
            if ASSET_CODE.search(line):
                raise _ParseError(f"a row inside the {open_label} label's block: {line[:80]!r}")
            labels[-1][open_label] = f"{labels[-1][open_label]} {line}"
            continue
        add_row_line(line)
    if carried:
        settle_page_break()
    if not seen_table or in_header:
        raise _ParseError("no transaction table")
    if buffer:
        rows.append(_row(buffer))
        labels.append({})
    result = []
    for row, fields in zip(rows, labels, strict=True):
        if fields.get("filing_status") is None:
            raise _ParseError("a row has no Filing Status")
        result.append({**row, "filing_status": fields["filing_status"],
                       "description": fields.get("description") or None})
    return result


def _row(lines):
    """The fields of one row from its lines. Raises _ParseError when it does not read."""
    joined = " ".join(lines)
    trade = TRADE.search(joined)
    if not trade:
        raise _ParseError(f"no type, dates and amount: {joined[:80]!r}")
    rest = " ".join((joined[:trade.start()] + " " + joined[trade.end():]).split())
    amount = trade.group("amount")
    if amount.endswith("-") and (tail := AMOUNT_TAIL.fullmatch(rest)):
        rest, amount = tail.group("rest"), f"{amount} {tail.group('high')}"
    match = ASSET.fullmatch(rest)
    if not match:
        raise _ParseError(f"no asset code: {joined[:80]!r}")
    kind = TRANSACTION_TYPES.get(trade.group("type"))
    if kind is None:
        raise _ParseError(f"unknown transaction type {trade.group('type')!r}")
    transaction_date = _us_date(trade.group("tx"))
    notification_date = _us_date(trade.group("notif"))
    if transaction_date is None or notification_date is None:
        raise _ParseError(f"bad date in {joined[:80]!r}")
    low, high = _amount(amount)
    asset = match.group("asset").strip()
    ticker = TICKER.search(asset)
    if ticker:
        asset = asset[:ticker.start()].strip()
    if not asset:
        raise _ParseError("no asset name")
    return {"owner": match.group("owner"), "asset_name": asset, "ticker": ticker and ticker.group("ticker"),
            "asset_type": match.group("code"), "transaction_type": kind, "transaction_date": transaction_date,
            "notification_date": notification_date, "amount_low": low, "amount_high": high}


def _amount(text):
    """(low, high) whole dollars; high is None for "Over $X" (low is X + 1)."""
    found = RANGE.fullmatch(text)
    if found:
        low, high = (int(part.replace(",", "")) for part in found.groups())
        if low > high:
            raise _ParseError(f"amount range {text!r} is reversed")
        return low, high
    found = OVER.fullmatch(text)
    if found:
        return int(found.group(1).replace(",", "")) + 1, None
    raise _ParseError(f"bad amount {text!r}")
