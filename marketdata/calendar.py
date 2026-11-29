"""US equity market calendar for 2026 and 2027, from a static NYSE table.

Extend HOLIDAYS and EARLY_CLOSES before 2028: dates outside the table raise.
"""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
FIRST_YEAR = 2026
LAST_YEAR = 2027
OPEN = time(9, 30)
CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)

HOLIDAYS = frozenset({
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
})
EARLY_CLOSES = frozenset({date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)})


class MarketCalendar:
    def is_trading_day(self, day):
        if not FIRST_YEAR <= day.year <= LAST_YEAR:
            raise ValueError(f"no market calendar for {day}: covered years are {FIRST_YEAR}-{LAST_YEAR}")
        return day.weekday() < 5 and day not in HOLIDAYS

    def session(self, day):
        """The day's (open, close) as aware New York times, or None when closed."""
        if not self.is_trading_day(day):
            return None
        close = EARLY_CLOSE if day in EARLY_CLOSES else CLOSE
        return (
            datetime.combine(day, OPEN, tzinfo=NEW_YORK),
            datetime.combine(day, close, tzinfo=NEW_YORK),
        )

    def is_open(self, asset_class, at):
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("is_open needs a timezone-aware datetime")
        if asset_class == "crypto":
            return True
        if asset_class not in ("stock", "option"):  # options trade in the stock session
            raise ValueError(f"unknown asset class {asset_class!r}")
        session = self.session(at.astimezone(NEW_YORK).date())
        return session is not None and session[0] <= at < session[1]
