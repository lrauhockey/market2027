"""Option contracts for the wheel: OCC symbols, collateral, the quote rule and settlement.

Short puts and covered calls only. The ledger rules are in docs/OPTIONS.md.
"""
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from marketdata.base import MarketDataError, Quote

logger = logging.getLogger("runner")

MULTIPLIER = 100  # shares per contract
STRIKE_STEP = Decimal("0.001")
STRIKE_LIMIT = Decimal(100000)
KINDS = {"P": "put", "C": "call"}
# Root (1 to 6, a letter first), YYMMDD, C or P, strike x 1000 in 8 digits. ASCII only.
OCC = re.compile(r"([A-Z][A-Z0-9]{0,5})([0-9]{6})([CP])([0-9]{8})")


@dataclass(frozen=True)
class Contract:
    underlying: str  # the OCC root: the stock symbol for a standard contract
    expiry: date
    kind: str  # "put" or "call"
    strike: Decimal


def parse_contract(symbol):
    """The Contract of an OCC symbol such as `XYZ270115P00045000`, or None when it is not one."""
    if not isinstance(symbol, str):
        return None
    match = OCC.fullmatch(symbol)
    if match is None:
        return None
    root, day, kind, strike = match.groups()
    try:
        expiry = date(2000 + int(day[:2]), int(day[2:4]), int(day[4:]))
    except ValueError:
        return None
    strike = Decimal(int(strike)) * STRIKE_STEP
    if strike == 0:
        return None
    return Contract(root, expiry, KINDS[kind], strike)


def contract_symbol(underlying, expiry, kind, strike):
    """The OCC symbol of a contract; the inverse of parse_contract."""
    if isinstance(strike, bool) or not isinstance(strike, (Decimal, int)):
        raise TypeError(f"strike must be Decimal or int, not {type(strike).__name__}")
    strike = Decimal(strike)
    if not strike.is_finite() or strike <= 0 or strike >= STRIKE_LIMIT or strike % STRIKE_STEP != 0:
        raise ValueError(f"strike {strike} is not a positive multiple of {STRIKE_STEP} below {STRIKE_LIMIT}")
    letters = {name: letter for letter, name in KINDS.items()}
    if kind not in letters:
        raise ValueError(f"kind must be put or call, not {kind!r}")
    if not isinstance(expiry, date) or isinstance(expiry, datetime):
        raise TypeError("expiry must be a date")
    symbol = f"{underlying}{expiry:%y%m%d}{letters[kind]}{int(strike / STRIKE_STEP):08d}"
    if parse_contract(symbol) != Contract(underlying, expiry, kind, strike):
        raise ValueError(f"no OCC symbol for {underlying!r} {expiry} {kind} {strike}")
    return symbol


def collateral_cents(contract, contracts):
    """Cash a short put reserves: strike x 100 shares x contracts, in cents (exact)."""
    return int(contract.strike * MULTIPLIER * contracts * 100)


def _positive(value):
    return (isinstance(value, Decimal) and value.is_finite() and value > 0)


def usable_option_quote(quote, symbol):
    """Whether `quote` can price option `symbol`: the one check of the ledger, the wheel and valuation.

    A `Quote` for this symbol with asset class `option`, a finite Decimal bid and ask
    both above 0, the bid at most the ask, and an aware timestamp.
    """
    if not isinstance(quote, Quote) or quote.symbol != symbol or quote.asset_class != "option":
        return False
    if not _positive(quote.bid) or not _positive(quote.ask) or quote.bid > quote.ask:
        return False
    stamp = quote.timestamp
    return isinstance(stamp, datetime) and stamp.tzinfo is not None and stamp.utcoffset() is not None


def good_close(value):
    """A usable settlement close: Decimal or int (not bool, not float), finite and > 0."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        return False
    if isinstance(value, Decimal) and not value.is_finite():
        return False
    return value > 0


def is_due(calendar, contract, now):
    """Whether `now` is at or after the session close of the contract's expiry day.

    False when the expiry day is not a trading day (it can never settle) or is
    outside the calendar's years.
    """
    try:
        session = calendar.session(contract.expiry)
    except ValueError:
        return False
    return session is not None and now.astimezone(UTC) >= session[1].astimezone(UTC)


def settle_due(ledger, market_data, competitor_id, now):
    """Settle every short option of `competitor_id` whose expiry day has closed by `now`.

    One `daily_bars(..., adjustment="raw")` call per expiry day for the underlyings
    due. An underlying with no bar for that exact day, or an unusable close, is left
    unsettled and logged; a MarketDataError leaves every option unsettled. Either is
    retried at the next real run. Returns {symbol: outcome} of the options settled.
    """
    due = defaultdict(list)  # expiry day -> [(symbol, contract)]
    for p in ledger.positions(competitor_id):
        contract = parse_contract(p["symbol"]) if p["asset_class"] == "option" else None
        if contract is None:
            continue
        if not is_due(market_data.calendar, contract, now):
            continue
        due[contract.expiry].append((p["symbol"], contract))
    settled = {}
    for day in sorted(due):
        underlyings = sorted({c.underlying for _s, c in due[day]})
        try:
            bars = market_data.daily_bars(underlyings, "stock", day, day, adjustment="raw")
        except MarketDataError as exc:
            logger.warning("%s: no settlement close for %s expiring %s: %s; retried at the next run",
                           competitor_id, ", ".join(s for s, _c in due[day]), day, " ".join(str(exc).split()))
            break
        for symbol, contract in due[day]:
            close = next((b.close for b in bars.get(contract.underlying, []) if b.day == day), None)
            if not good_close(close):
                logger.warning("%s: no usable %s close for %s on %s; retried at the next run",
                               competitor_id, contract.underlying, symbol, day)
                continue
            settled[symbol] = ledger.settle_option(competitor_id, symbol, close)
    return settled
