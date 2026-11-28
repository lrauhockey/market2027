"""Technical analysis of a holding from its daily closes, ported from the old app.

Pure and exact: Decimal in, Decimal out, no I/O. The signal is information for
the model's own judgement, not a rule it must follow.
"""
from dataclasses import dataclass
from decimal import Decimal

MIN_CLOSES = 50
RANK_DAYS = 21
HIGH_RANK = Decimal("0.9")
LOW_RANK = Decimal("0.75")


@dataclass(frozen=True)
class Analysis:
    sma20: Decimal
    sma50: Decimal
    rank: Decimal  # percentile rank of the last close among the last 21 closes
    signal: str  # "SELL", "HOLD" or "NEUTRAL"
    reason: str


def analyze(closes):
    """The analysis of `closes` (oldest first), or None with fewer than 50."""
    closes = list(closes)
    if len(closes) < MIN_CLOSES:
        return None
    sma20 = sum(closes[-20:], Decimal(0)) / 20
    sma50 = sum(closes[-50:], Decimal(0)) / 50
    window = closes[-RANK_DAYS:]
    last = window[-1]
    below = sum(1 for c in window if c < last)
    equal = sum(1 for c in window if c == last)  # the last close included
    rank = (below + Decimal(equal + 1) / 2) / RANK_DAYS  # average rank of ties, as pandas
    if rank > HIGH_RANK:
        signal, reason = "SELL", "21-day percentile rank above 0.9"
    elif sma20 < sma50:
        signal, reason = "SELL", "SMA20 below SMA50"
    elif sma20 > sma50 and rank < LOW_RANK:
        signal, reason = "HOLD", "SMA20 above SMA50 and 21-day percentile rank below 0.75"
    else:
        signal, reason = "NEUTRAL", "no signal"
    return Analysis(sma20, sma50, rank, signal, reason)
