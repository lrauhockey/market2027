"""Fakes for the SEC client tests: fixture replies, a recording session and a fake clock."""
from datetime import UTC, datetime
from pathlib import Path

from marketdata.sec import FACTS_URL, TICKERS_URL, SecClient

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sec"
USER_AGENT = "Market2027 test@example.com"
NOW = datetime(2027, 1, 4, 14, 46, tzinfo=UTC)
CIKS = {"SAMP": "0000320193", "FIVE": "0001111111", "FOUR": "0002222222", "MISS": "0003333333",
        "GOOGL": "0001652044", "BRK.B": "0001067983", "NONE": "0004444444"}


def fixture(name):
    return (FIXTURES / name).read_text()


def facts_url(symbol):
    return FACTS_URL.format(cik=CIKS[symbol])


class FakeResponse:
    def __init__(self, status_code=200, text="{}"):
        self.status_code = status_code
        self.text = text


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

    Unlisted companyfacts URLs get 404; the ticker map is the fixture by default.
    """

    def __init__(self, replies=None, time=None):
        self.replies = {TICKERS_URL: FakeResponse(text=fixture("company_tickers.json")),
                        facts_url("SAMP"): FakeResponse(text=fixture("sample.json")),
                        facts_url("FIVE"): FakeResponse(text=fixture("five.json")),
                        facts_url("FOUR"): FakeResponse(text=fixture("four.json")),
                        facts_url("MISS"): FakeResponse(text=fixture("missing.json")),
                        facts_url("GOOGL"): FakeResponse(text=fixture("five.json")),
                        facts_url("BRK.B"): FakeResponse(text=fixture("four.json")),
                        **(replies or {})}
        self.time = time
        self.calls = []

    def get(self, url, headers=None, timeout=None, allow_redirects=True, **kwargs):
        assert not kwargs, kwargs
        self.calls.append({"url": url, "headers": headers, "timeout": timeout, "allow_redirects": allow_redirects,
                           "at": None if self.time is None else self.time.now})
        reply = self.replies.get(url, FakeResponse(404, "Not Found"))
        if isinstance(reply, list):
            reply = reply.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def urls(self):
        return [call["url"] for call in self.calls]


def make_client(tmp_path, replies=None, user_agent=USER_AGENT):
    time = FakeTime()
    session = FakeSession(replies, time)
    client = SecClient(user_agent, tmp_path / "cache" / "sec_cache.db", session=session, sleep=time.sleep,
                       monotonic=time.monotonic)
    return client, session, time
