"""Types shared by every congressional disclosure source.

A source reads public disclosures only, with an honest, fixed User-Agent that
names the app: no browser User-Agent, no headless browser, no JS execution, no
challenge solving and no cookie replay. See docs/CONGRESS-DATA.md.
"""
from dataclasses import dataclass
from datetime import date
from typing import Protocol

USER_AGENT = "Market2027/1.0 (personal research)"

PARSED = "parsed"
PAPER = "paper"  # no extractable text: a scanned paper filing
PARSE_ERROR = "parse_error"
STATUSES = (PARSED, PAPER, PARSE_ERROR)


class CongressDataError(Exception):
    """A request, reply or input that a disclosure source cannot use."""


class Blocked(CongressDataError):
    """HTTP 429 or 403: rate-limited or blocked; no more requests in this run."""


@dataclass(frozen=True)
class Filing:
    source: str
    doc_id: str  # digits only
    chamber: str  # "house"
    first_name: str
    last_name: str
    suffix: str | None
    state_district: str
    filing_date: date
    year: int


@dataclass(frozen=True)
class Transaction:
    row_number: int  # 1-based position of the row in the filing
    owner: str | None  # SP, JT, DC, or None for the member
    asset_name: str
    ticker: str | None
    asset_type: str  # the two-letter code, for example ST, GS, OP
    transaction_type: str  # purchase, sale, partial_sale or exchange
    transaction_date: date
    notification_date: date
    amount_low: int  # whole dollars
    amount_high: int | None  # None for an "Over $X" amount
    filing_status: str
    description: str | None


@dataclass(frozen=True)
class FilingResult:
    status: str  # parsed, paper or parse_error
    transactions: tuple = ()  # Transactions when parsed, else empty


class DisclosureSource(Protocol):
    name: str

    def filings(self, year: int) -> list[Filing]:
        """The year's periodic transaction reports. Raises CongressDataError."""

    def transactions(self, filing: Filing) -> FilingResult:
        """The filing's transactions, or why there are none. Raises CongressDataError."""
