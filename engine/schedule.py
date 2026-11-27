"""When strategies run: New York wall times, aware of the market calendar and DST.

A fixed-time slot exists only inside that day's session (open <= t < close).
On an early-close day a time between the early close and the normal 16:00 close
moves earlier by the same amount, so it stays as many minutes before the close
(15:45 becomes 12:45 on a 13:00 close).
A wall time that does not exist (spring forward) has no slot; one that occurs
twice (fall back) has one slot, at its first occurrence (fold=0).
"""
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from marketdata.calendar import CLOSE, NEW_YORK

KINDS = ("market_days", "weekly", "monthly", "market_interval", "every_day")
MINUTES_PER_DAY = 1440


@dataclass(frozen=True)
class Schedule:
    name: str
    kind: str
    times: tuple = ()
    minutes: int | None = None

    def __post_init__(self):
        if not isinstance(self.name, str):
            raise TypeError(f"schedule name must be a str, not {type(self.name).__name__}")
        if not self.name:
            raise ValueError("schedule name must not be empty")
        if self.kind not in KINDS:
            raise ValueError(f"unknown schedule kind {self.kind!r}")
        if not isinstance(self.times, tuple):
            raise TypeError("schedule times must be a tuple")
        for t in self.times:
            if not isinstance(t, time):
                raise TypeError(f"schedule time must be a datetime.time, not {type(t).__name__}")
            if t.tzinfo is not None:
                raise ValueError(f"schedule time {t} must be a naive New York wall time")
            if t.second or t.microsecond:
                raise ValueError(f"schedule time {t} must have zero seconds and microseconds")
        if self.kind in ("market_interval", "every_day"):
            if self.times:
                raise ValueError(f"{self.kind} schedules take minutes, not times")
            if not isinstance(self.minutes, int) or isinstance(self.minutes, bool):
                raise TypeError(f"minutes must be an int, not {type(self.minutes).__name__}")
            if self.minutes <= 0:
                raise ValueError(f"minutes must be > 0, not {self.minutes}")
            if self.kind == "every_day" and MINUTES_PER_DAY % self.minutes:
                raise ValueError(f"every_day minutes must divide {MINUTES_PER_DAY}, not {self.minutes}")
        else:
            if self.minutes is not None:
                raise ValueError(f"{self.kind} schedules take times, not minutes")
            if not self.times:
                raise ValueError(f"{self.kind} schedule needs at least one time")
            if self.kind in ("weekly", "monthly") and len(self.times) != 1:
                raise ValueError(f"{self.kind} schedule takes exactly one time")

    @classmethod
    def market_days(cls, name, *times):
        """Every trading day at each time."""
        return cls(name, "market_days", tuple(times))

    @classmethod
    def weekly(cls, name, at):
        """The first trading day of each ISO week at `at`."""
        return cls(name, "weekly", (at,))

    @classmethod
    def monthly(cls, name, at):
        """The first trading day of each month at `at`."""
        return cls(name, "monthly", (at,))

    @classmethod
    def market_interval(cls, name, minutes):
        """Each trading day at the open, then every `minutes` while before the close."""
        return cls(name, "market_interval", minutes=minutes)

    @classmethod
    def every_day(cls, name, minutes):
        """Every calendar day at local midnight, then every `minutes` of wall time."""
        return cls(name, "every_day", minutes=minutes)


market_days = Schedule.market_days
weekly = Schedule.weekly
monthly = Schedule.monthly
market_interval = Schedule.market_interval
every_day = Schedule.every_day


def _wall(day, t):
    """The aware New York time for a wall time, or None when it does not exist."""
    at = datetime.combine(day, t, tzinfo=NEW_YORK)  # fold=0: first occurrence
    if at.astimezone(UTC).astimezone(NEW_YORK).replace(tzinfo=None) != datetime.combine(day, t):
        return None
    return at


def _first_trading_day(calendar, day, first):
    """Is `day` the first trading day from `first` (the week's Monday or the month's 1st)?"""
    if not calendar.is_trading_day(day):
        return False
    d = first
    while d < day:
        if calendar.is_trading_day(d):
            return False
        d += timedelta(days=1)
    return True


def _day_slots(schedule, calendar, day):
    if schedule.kind == "every_day":
        walls = (time(m // 60, m % 60) for m in range(0, MINUTES_PER_DAY, schedule.minutes))
        return [at for at in (_wall(day, t) for t in walls) if at is not None]
    session = calendar.session(day)
    if session is None:
        return []
    open_, close = session
    if schedule.kind == "market_interval":
        result = []
        at = open_.astimezone(UTC)
        while at < close:
            result.append(at)
            at += timedelta(minutes=schedule.minutes)
        return result
    if schedule.kind == "weekly" and not _first_trading_day(
            calendar, day, day - timedelta(days=day.weekday())):
        return []
    if schedule.kind == "monthly" and not _first_trading_day(calendar, day, day.replace(day=1)):
        return []
    # In UTC: same-zone New York arithmetic is by wall time.
    open_, close = open_.astimezone(UTC), close.astimezone(UTC)
    normal_close = datetime.combine(day, CLOSE, tzinfo=NEW_YORK).astimezone(UTC)
    result = []
    for t in schedule.times:
        at = _wall(day, t)
        if at is None:
            continue
        at = at.astimezone(UTC)
        if close <= at < normal_close:  # early close: same minutes before the close
            at = close - (normal_close - at)
        if open_ <= at < close:
            result.append(at)
    return result


def slots(schedule, calendar, start, end):
    """Every slot s with start <= s < end, sorted, as aware UTC datetimes."""
    for name, value in (("start", start), ("end", end)):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{name} must be a timezone-aware datetime")
    # Compare in UTC: same-zone New York datetimes compare by wall time around the fall back.
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    result = set()
    day = start.astimezone(NEW_YORK).date()
    last = end.astimezone(NEW_YORK).date()
    while day <= last:
        # Skip a day whose first possible slot (local midnight) is already past `end`.
        if datetime.combine(day, time(0), tzinfo=NEW_YORK) >= end:
            break
        for at in _day_slots(schedule, calendar, day):
            if start <= at < end:
                result.add(at.astimezone(UTC))
        day += timedelta(days=1)
    return sorted(result)
