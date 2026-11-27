"""Types the engine accepts from market data providers."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True)
class Quote:
    symbol: str
    asset_class: str  # "stock" or "crypto"
    price: Decimal
    timestamp: datetime  # timezone-aware


class MarketCalendar(Protocol):
    def is_open(self, asset_class: str, at: datetime) -> bool: ...
