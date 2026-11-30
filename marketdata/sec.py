"""SEC EDGAR company facts for the oversold quality filter. GET only, two URLs, cached 7 days.

The only code that talks to the SEC. It follows the SEC fair-access rules: a
contact User-Agent, at most 10 requests per second and no retry; HTTP 429 or 403
stops the rest of the lookup. Lookups never raise for network, status or body
problems: each symbol gets CompanyFacts or an `Unavailable` reason. See
docs/DATA.md "SEC EDGAR".
"""
import json
import logging
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import requests

log = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
TIMEOUT = 30  # seconds per HTTP call
MIN_GAP = 0.1  # seconds between request starts: 10 requests per second at most
TTL = timedelta(days=7)
DEFAULT_CACHE = Path(__file__).resolve().parent.parent / "data" / "sec_cache.db"
TICKERS_KEY = "tickers"
ANNUAL_FORMS = ("10-K", "10-K/A")
ANNUAL_DAYS = (350, 380)  # a duration's end - start, inclusive
MAX_EXPONENT = 30  # a val whose adjusted exponent is beyond +-30 is dropped as absurd

NO_USER_AGENT = "no_user_agent"
NO_CIK = "no_cik"
NO_FACTS = "no_facts"
SEC_ERROR = "sec_error"

# Input -> us-gaap concepts, in priority order (docs/OVERSOLD.md "Quality filter").
INPUTS = {
    "Assets": ("Assets",),
    "Liabilities": ("Liabilities",),
    "Equity": ("StockholdersEquity",),
    "CurrentAssets": ("AssetsCurrent",),
    "CurrentLiabilities": ("LiabilitiesCurrent",),
    "Cash": ("CashAndCashEquivalentsAtCarryingValue",),
    "ShortTermInvestments": ("ShortTermInvestments",),
    "Revenue": ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"),
    "OperatingIncome": ("OperatingIncomeLoss",),
    "InterestExpense": ("InterestExpense",),
    "NetIncome": ("NetIncomeLoss",),
    "OperatingCashFlow": ("NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByOperatingActivities"),
    "CapEx": ("PaymentsToAcquirePropertyPlantAndEquipment",),
}
CONCEPTS = tuple(dict.fromkeys(c for concepts in INPUTS.values() for c in concepts))
EARNINGS = "NetIncomeLoss"
EARNINGS_YEARS = 10


@dataclass(frozen=True)
class CompanyFacts:
    cik: str  # 10 digits
    period_end: date | None
    values: dict  # {input: Decimal}, only the inputs present
    earnings: tuple  # NetIncomeLoss per fiscal year, newest first, at most 10


@dataclass(frozen=True)
class Unavailable:
    reason: str  # no_user_agent, no_cik, no_facts or sec_error
    cik: str | None = None


class SecError(Exception):
    """A request or reply that gives sec_error."""


class Blocked(SecError):
    """HTTP 429 or 403: rate-limited or blocked; no more requests in this lookup."""


class _NotFound(Exception):
    pass


class SecClient:
    def __init__(self, user_agent, cache_path, session=None, sleep=time.sleep, monotonic=time.monotonic):
        self.user_agent = user_agent
        self.cache_path = Path(cache_path)
        self._session = session or requests.Session()
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_start = None

    def lookup(self, symbols, now):
        """{symbol: CompanyFacts or Unavailable} for every symbol, in one pass."""
        symbols = list(symbols)
        if not self.user_agent.strip():
            log.warning("SEC_USER_AGENT is empty: no SEC request, every symbol is no_user_agent")
            return {symbol: Unavailable(NO_USER_AGENT) for symbol in symbols}
        now = now.astimezone(UTC)
        try:
            tickers = self._tickers(now)
        except SecError:
            return {symbol: Unavailable(SEC_ERROR) for symbol in symbols}
        result = {}
        by_cik = {}
        blocked = False
        for symbol in symbols:
            cik = tickers.get(symbol.upper().replace(".", "-"))
            if blocked:
                result[symbol] = Unavailable(SEC_ERROR, cik)
            elif cik is None:
                result[symbol] = Unavailable(NO_CIK)
            else:
                if cik not in by_cik:
                    try:
                        by_cik[cik] = self._facts(cik, now)
                    except Blocked:
                        blocked = True
                        result[symbol] = Unavailable(SEC_ERROR, cik)
                        continue
                    except SecError:
                        by_cik[cik] = Unavailable(SEC_ERROR, cik)  # this lookup only: never cached
                result[symbol] = by_cik[cik]
        return result

    def tickers(self, now):
        """{ticker: 10-digit CIK} from a fresh cache entry or one request. Raises SecError
        (scripts/preflight.py's check; lookups use it through `lookup`)."""
        return self._tickers(now.astimezone(UTC))

    def _tickers(self, now):
        """{ticker: 10-digit CIK} from a fresh cache entry or one request."""
        cached = self._read(TICKERS_KEY, now)
        if cached is not None:
            return cached
        reply = self._get(TICKERS_URL)
        try:
            tickers = ticker_map(reply)
        except SecError as exc:
            log.warning("SEC ticker map has the wrong shape: %s", exc)
            raise
        self._write(TICKERS_KEY, now, tickers)
        return tickers

    def _facts(self, cik, now):
        """CompanyFacts or Unavailable(no_facts) from a fresh cache entry or one request."""
        key = f"facts:{cik}"
        cached = self._read(key, now)
        if cached is None:
            try:
                reply = self._get(FACTS_URL.format(cik=cik), found=True)
            except _NotFound:
                cached = {"facts": None}
            else:
                try:
                    cached = {"facts": reduce(reply)}
                except SecError as exc:
                    log.warning("SEC companyfacts for CIK%s has the wrong shape: %s", cik, exc)
                    raise
            self._write(key, now, cached)
        if cached["facts"] is None:
            return Unavailable(NO_FACTS, cik)
        return extract(cik, cached["facts"])

    def _get(self, url, found=False):
        """One spaced GET, parsed with Decimal numbers. `found`: a 404 raises _NotFound."""
        if self._last_start is not None:
            gap = self._monotonic() - self._last_start
            if gap < MIN_GAP:
                self._sleep(MIN_GAP - gap)
        self._last_start = self._monotonic()
        name = url.rsplit("/", 1)[-1]
        try:
            response = self._session.get(url, headers={"User-Agent": self.user_agent,
                                                       "Accept-Encoding": "gzip, deflate"},
                                          timeout=TIMEOUT, allow_redirects=False)
        except (requests.RequestException, UnicodeError, ValueError) as exc:
            # UnicodeError/ValueError: a User-Agent the HTTP library cannot send as a header.
            log.warning("SEC request for %s failed: %s", name, type(exc).__name__)
            raise SecError(type(exc).__name__) from None
        if response.status_code in (429, 403):
            log.warning("SEC returned HTTP %s for %s: rate-limited or blocked, stopping this lookup",
                        response.status_code, name)
            raise Blocked(str(response.status_code))
        if found and response.status_code == 404:
            raise _NotFound()
        if not 200 <= response.status_code < 300:
            log.warning("SEC returned HTTP %s for %s", response.status_code, name)
            raise SecError(str(response.status_code))
        try:
            return json.loads(response.text, parse_float=Decimal, parse_constant=Decimal)
        except (ValueError, ArithmeticError, RecursionError) as exc:
            log.warning("SEC reply for %s is not JSON: %s", name, type(exc).__name__)
            raise SecError(type(exc).__name__) from None

    def _read(self, key, now):
        """The cached value of `key` while fresh, else None. Creates no file."""
        if not self.cache_path.exists():
            return None
        with closing(sqlite3.connect(self.cache_path)) as conn:
            # A file without the table (a first write cut short) is an empty cache.
            table = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sec_cache'")
            if table.fetchone() is None:
                return None
            row = conn.execute("SELECT fetched_at, body FROM sec_cache WHERE key = ?", (key,)).fetchone()
        if row is None or now - datetime.fromisoformat(row[0]) >= TTL:
            return None
        return json.loads(row[1])

    def _write(self, key, now, value):
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.cache_path)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS sec_cache "
                         "(key TEXT PRIMARY KEY, fetched_at TEXT NOT NULL, body TEXT NOT NULL)")
            conn.execute("INSERT OR REPLACE INTO sec_cache (key, fetched_at, body) VALUES (?, ?, ?)",
                         (key, now.isoformat(), json.dumps(value)))


def ticker_map(data):
    """{ticker: 10-digit CIK} from company_tickers.json. Raises SecError on another shape."""
    if not isinstance(data, dict):
        raise SecError("not an object")
    tickers = {}
    for row in data.values():
        if not isinstance(row, dict) or not isinstance(row.get("ticker"), str):
            raise SecError("a row has no ticker")
        cik = row.get("cik_str")
        if isinstance(cik, bool) or not isinstance(cik, int) or not 0 < cik < 10 ** 10:
            raise SecError("a row has no CIK")
        tickers.setdefault(row["ticker"].upper(), f"{cik:010d}")
    if not tickers:
        raise SecError("the map is empty")
    return tickers


def reduce(reply):
    """{concept: [entry]} of the listed concepts' units.USD entries, with text fields only.

    An entry keeps form, val (as text), start, end and filed. Entries that could
    never be annual (val not an int or Decimal, a field not text) are dropped, so
    the reduced value is plain JSON and a cached reply extracts the same way. So is
    an absurd val (adjusted exponent beyond MAX_EXPONENT), so it never reaches the
    formulas. Raises SecError when the reply does not have the companyfacts shape:
    an object with a `facts` object (whose `us-gaap` may be absent).
    """
    if not isinstance(reply, dict) or not isinstance(reply.get("facts"), dict):
        raise SecError("companyfacts has no facts object")
    gaap = reply["facts"].get("us-gaap", {})
    if not isinstance(gaap, dict):
        raise SecError("companyfacts has no us-gaap object")
    result = {}
    for concept in CONCEPTS:
        if concept not in gaap:
            continue
        units = gaap[concept].get("units", {}) if isinstance(gaap[concept], dict) else None
        entries = units.get("USD", []) if isinstance(units, dict) else None
        if not isinstance(entries, list):
            raise SecError(f"{concept} has no USD list")
        kept = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise SecError(f"{concept} entry is not an object")
            val = entry.get("val")
            if isinstance(val, bool) or not isinstance(val, (int, Decimal)):
                continue
            if Decimal(val).is_finite() and abs(Decimal(val).adjusted()) > MAX_EXPONENT:
                continue
            fields = {k: entry.get(k) for k in ("form", "start", "end", "filed")}
            if not all(isinstance(fields[k], str) for k in ("form", "end", "filed")):
                continue
            if fields["start"] is not None and not isinstance(fields["start"], str):
                continue
            kept.append({**fields, "val": str(val)})
        result[concept] = kept
    return result


def annual(entry):
    """(end, filed, Decimal value, is a duration) for an annual entry, else None."""
    if entry["form"] not in ANNUAL_FORMS:
        return None
    value = Decimal(entry["val"])
    if not value.is_finite():
        return None
    try:
        end = date.fromisoformat(entry["end"])
        filed = date.fromisoformat(entry["filed"])
        start = None if entry["start"] is None else date.fromisoformat(entry["start"])
    except ValueError:
        return None
    if start is not None and not ANNUAL_DAYS[0] <= (end - start).days <= ANNUAL_DAYS[1]:
        return None
    return end, filed, value, start is not None


def by_end(entries, durations_only=False):
    """{end: value} of the annual entries; for one end the latest `filed` wins, then the later entry."""
    best = {}
    for entry in entries:
        found = annual(entry)
        if found is None or (durations_only and not found[3]):
            continue
        end, filed, value, _duration = found
        if end not in best or filed >= best[end][0]:
            best[end] = (filed, value)
    return {end: value for end, (_filed, value) in best.items()}


def extract(cik, facts):
    """CompanyFacts from reduced facts: one annual value per input, all from the latest period."""
    latest = {}
    for name, concepts in INPUTS.items():
        for concept in concepts:
            values = by_end(facts.get(concept, []))
            if values:
                end = max(values)
                if name not in latest or end > latest[name][0]:
                    latest[name] = (end, values[end])
    period_end = max((end for end, _v in latest.values()), default=None)
    values = {name: value for name, (end, value) in latest.items() if end == period_end}
    earnings = by_end(facts.get(EARNINGS, []), durations_only=True)
    history = tuple(earnings[end] for end in sorted(earnings, reverse=True)[:EARNINGS_YEARS])
    return CompanyFacts(cik=cik, period_end=period_end, values=values, earnings=history)
