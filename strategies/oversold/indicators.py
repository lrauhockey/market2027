"""Williams %R and its trend, ported from the old scanner, in pandas (no TA-Lib).

%R is a ratio, not money: it is computed in float64, then rounded half-even to
4 places as a Decimal, and every decision uses that Decimal. See docs/OVERSOLD.md.
"""
import math
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

import pandas as pd

PERIOD = 21
EMA_SPAN = 13
PLACES = Decimal("0.0001")


@dataclass(frozen=True)
class Analysis:
    williams_r: Decimal  # last %R, 4 places
    williams_r_ema: Decimal | None  # last EMA of %R, 4 places
    trend_confirmed: bool  # %R below its EMA and the EMA falling (information only)
    close: Decimal
    day: date


def _floats(values):
    return pd.Series([float(v) for v in values], dtype="float64")


def williams_r(highs, lows, closes, period=PERIOD):
    """(HH - close) / (HH - LL) * -100 over `period` rows; NaN before that and where HH == LL."""
    high, low, close = _floats(highs), _floats(lows), _floats(closes)
    hh = high.rolling(period).max()
    ll = low.rolling(period).min()
    return ((hh - close) / (hh - ll) * -100).where(hh != ll)


def ema(series, span=EMA_SPAN):
    return series.ewm(span=span, adjust=False).mean()


def _good(value):
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _rounded(value):
    # + 0 turns a -0.0000 (close at the high) into 0.0000.
    return Decimal(value).quantize(PLACES, ROUND_HALF_EVEN) + 0


def analyze(bars, period=PERIOD):
    """An Analysis of daily bars (oldest first), or a skip reason string."""
    for bar in bars:
        if not (_good(bar.high) and _good(bar.low) and _good(bar.close)) or bar.high < bar.low:
            return "bad_data"
    if len(bars) < period:
        return "not_enough_data"
    window = bars[-period:]
    if max(b.high for b in window) == min(b.low for b in window):
        return "no_range"
    wr = williams_r([b.high for b in bars], [b.low for b in bars], [b.close for b in bars], period)
    line = ema(wr)
    last = float(wr.iloc[-1])
    if math.isnan(last):  # a range too small to survive the float conversion
        return "no_range"
    last_ema = float(line.iloc[-1])
    trend = bool(line.notna().sum() >= 3 and last < last_ema and last_ema - float(line.iloc[-3]) < 0)
    return Analysis(
        williams_r=_rounded(last),
        williams_r_ema=None if math.isnan(last_ema) else _rounded(last_ema),
        trend_confirmed=trend,
        close=bars[-1].close,
        day=bars[-1].day,
    )
