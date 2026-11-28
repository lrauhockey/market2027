"""Fakes for the congress disclosure tests: fixture replies, a recording session and a fake clock."""
import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from marketdata.congress.house import INDEX_URL, PTR_URL, HouseClerkSource
from marketdata.congress.store import CongressStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "congress"
NOW = datetime(2026, 11, 28, 14, 0, tzinfo=UTC)  # 09:00 in New York
INDEX_2026 = INDEX_URL.format(year=2026)
INDEX_2025 = INDEX_URL.format(year=2025)
HERN, CASE, PAPER_ID = "20036875", "20036891", "9116403"  # the fixture filings inside the 60-day window


def fixture(name):
    return (FIXTURES / name).read_bytes()


def pdf_url(doc_id, year=2026):
    return PTR_URL.format(year=year, doc_id=doc_id)


def index_zip(year, members=""):
    """A {year}FD.zip whose XML holds the given <Member> elements."""
    xml = f'<?xml version="1.0" encoding="utf-8"?>\n<FinancialDisclosure>\n{members}</FinancialDisclosure>'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{year}FD.xml", xml)
    return buffer.getvalue()


def member(doc_id, filing_date, last="Doe", first="Jane", state="CA01", filing_type="P", year=2025):
    return (f"  <Member><Prefix /><Last>{last}</Last><First>{first}</First><Suffix /><FilingType>{filing_type}"
            f"</FilingType><StateDst>{state}</StateDst><Year>{year}</Year><FilingDate>{filing_date}</FilingDate>"
            f"<DocID>{doc_id}</DocID></Member>\n")


class FakeResponse:
    def __init__(self, status_code=200, content=b""):
        self.status_code = status_code
        self.content = content
        self.closed = False

    def iter_content(self, chunk_size):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]

    def close(self):
        self.closed = True


class FakeTime:
    """A monotonic clock that only `sleep` moves."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeSession:
    """Answers each GET from `replies` (url -> FakeResponse, exception, or a list used in turn).

    By default: the trimmed 2026 index, an empty 2025 index and the three fixture PDFs.
    Unlisted URLs get 404.
    """

    def __init__(self, replies=None, time=None):
        self.replies = {INDEX_2026: FakeResponse(content=fixture("2026FD.zip")),
                        INDEX_2025: FakeResponse(content=index_zip(2025)),
                        pdf_url(HERN): FakeResponse(content=fixture(f"{HERN}.pdf")),
                        pdf_url(CASE): FakeResponse(content=fixture(f"{CASE}.pdf")),
                        pdf_url(PAPER_ID): FakeResponse(content=fixture(f"{PAPER_ID}.pdf")),
                        **(replies or {})}
        self.time = time
        self.calls = []

    def get(self, url, headers=None, timeout=None, allow_redirects=True, stream=False, **kwargs):
        assert not kwargs, kwargs
        self.calls.append({"url": url, "headers": headers, "timeout": timeout, "allow_redirects": allow_redirects,
                           "stream": stream, "at": None if self.time is None else self.time.now})
        reply = self.replies.get(url, FakeResponse(404, b"Not Found"))
        if isinstance(reply, list):
            reply = reply.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def urls(self):
        return [call["url"] for call in self.calls]


def make_source(replies=None):
    time = FakeTime()
    session = FakeSession(replies, time)
    source = HouseClerkSource(session=session, sleep=time.sleep, monotonic=time.monotonic)
    return source, session, time


def make_store(tmp_path):
    return CongressStore(tmp_path / "store" / "congress.db")
