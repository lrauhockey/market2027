"""Types shared by every market data provider."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from marketdata.calendar import MarketCalendar

# check_data.py only. The option limit equals the seasons' stale_quote_seconds.option.
STALENESS_LIMITS = {"stock": timedelta(minutes=15), "crypto": timedelta(minutes=5),
                    "option": timedelta(seconds=1200)}
ADJUSTMENTS = ("split", "raw")  # daily_bars adjustment values


class MarketDataError(Exception):
    """A market data request failed."""


@dataclass(frozen=True)
class Quote:
    symbol: str
    asset_class: str
    price: Decimal  # stock: latest trade price; crypto and option: bid/ask midpoint
    bid: Decimal | None
    ask: Decimal | None
    timestamp: datetime  # UTC time of that trade (stock) or bid/ask quote (crypto, option)
    feed: str


@dataclass(frozen=True)
class Bar:
    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


def is_stale(quote, now):
    return now - quote.timestamp > STALENESS_LIMITS[quote.asset_class]


class MarketDataProvider(Protocol):
    """A source of prices. Symbols with no data are absent from the results."""

    calendar: MarketCalendar

    def latest_quotes(self, symbols, asset_class) -> dict[str, Quote]: ...

    def daily_bars(self, symbols, asset_class, start: date, end: date,
                   adjustment="split") -> dict[str, list[Bar]]:
        """Daily bars from start to end inclusive, oldest first. `adjustment`: "split" or "raw"."""
        ...

    def option_chain(self, underlying, kind, expiry_from: date, expiry_to: date, strike_low: Decimal,
                     strike_high: Decimal) -> dict[str, Quote]:
        """{OCC symbol: Quote} of the underlying's `kind` contracts in the ranges with a usable quote."""
        ...


def check_adjustment(adjustment):
    if adjustment not in ADJUSTMENTS:
        raise ValueError(f"adjustment must be split or raw, not {adjustment!r}")
