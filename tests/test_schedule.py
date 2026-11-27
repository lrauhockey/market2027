from datetime import UTC, datetime, time

import pytest

from engine.schedule import (
    Schedule,
    every_day,
    market_days,
    market_interval,
    monthly,
    slots,
    weekly,
)
from marketdata.calendar import NEW_YORK, MarketCalendar

CAL = MarketCalendar()


def ny(*args):
    return datetime(*args, tzinfo=NEW_YORK)


def utc(*args):
    return datetime(*args, tzinfo=UTC)


def day_slots(schedule, y, m, d):
    start = ny(y, m, d)
    return slots(schedule, CAL, start, ny(y, m, d + 1))


def test_weekend_has_no_slots():
    got = slots(market_days("d", time(9, 45)), CAL, ny(2027, 1, 8), ny(2027, 1, 12))
    assert got == [utc(2027, 1, 8, 14, 45), utc(2027, 1, 11, 14, 45)]


def test_holiday_has_no_slot_and_weekly_moves_to_next_trading_day():
    got = slots(market_days("d", time(9, 45)), CAL, ny(2027, 1, 15), ny(2027, 1, 20))
    assert got == [utc(2027, 1, 15, 14, 45), utc(2027, 1, 19, 14, 45)]
    w = weekly("w", time(9, 35))
    assert slots(w, CAL, ny(2027, 1, 18), ny(2027, 1, 25)) == [utc(2027, 1, 19, 14, 35)]
    assert slots(w, CAL, ny(2027, 1, 11), ny(2027, 1, 18)) == [utc(2027, 1, 11, 14, 35)]


def test_dst_spring_forward_market_days():
    got = slots(market_days("d", time(9, 45)), CAL, ny(2027, 3, 12), ny(2027, 3, 16))
    assert got == [utc(2027, 3, 12, 14, 45), utc(2027, 3, 15, 13, 45)]


def test_every_day_skips_missing_hour_in_spring():
    got = day_slots(every_day("c", 30), 2027, 3, 14)
    assert len(got) == 46
    i = got.index(utc(2027, 3, 14, 6, 30))
    assert got[i + 1] == utc(2027, 3, 14, 7, 0)


def test_every_day_runs_repeated_hour_once_in_fall():
    got = day_slots(every_day("c", 30), 2027, 11, 7)
    assert len(got) == 48
    i = got.index(utc(2027, 11, 7, 5, 0))
    assert got[i:i + 3] == [utc(2027, 11, 7, 5, 0), utc(2027, 11, 7, 5, 30), utc(2027, 11, 7, 7, 0)]


def test_every_day_four_hours_on_dst_day():
    got = day_slots(every_day("c", 240), 2027, 3, 14)
    assert len(got) == 6
    assert got[:2] == [utc(2027, 3, 14, 5, 0), utc(2027, 3, 14, 8, 0)]


def test_every_day_ignores_market_calendar():
    assert len(day_slots(every_day("c", 240), 2027, 1, 9)) == 6  # Saturday
    assert len(day_slots(every_day("c", 240), 2027, 1, 18)) == 6  # holiday


def test_market_interval_and_early_close():
    s = market_interval("s", 30)
    full = day_slots(s, 2027, 1, 4)
    assert len(full) == 13
    assert full[0] == ny(2027, 1, 4, 9, 30) and full[-1] == ny(2027, 1, 4, 15, 30)
    early = day_slots(s, 2026, 11, 27)
    assert len(early) == 7
    assert early[-1] == ny(2026, 11, 27, 12, 30)
    assert day_slots(s, 2027, 1, 9) == []


def test_early_close_moves_late_fixed_times_before_the_close():
    s = market_days("x", time(9, 45), time(12, 30), time(13, 0), time(15, 45), time(15, 59), time(16, 0))
    for y, m, d in ((2026, 11, 27), (2026, 12, 24), (2027, 11, 26)):
        assert day_slots(s, y, m, d) == [ny(y, m, d, 9, 45), ny(y, m, d, 10, 0), ny(y, m, d, 12, 30),
                                         ny(y, m, d, 12, 45), ny(y, m, d, 12, 59)]
    assert day_slots(market_days("x", time(15, 45)), 2027, 1, 4) == [ny(2027, 1, 4, 15, 45)]
    # A moved time that lands on another listed time is one slot.
    assert day_slots(market_days("x", time(10, 0), time(13, 0)), 2026, 11, 27) == [ny(2026, 11, 27, 10, 0)]


def test_monthly_first_trading_day():
    got = slots(monthly("m", time(9, 35)), CAL, ny(2027, 1, 1), ny(2027, 6, 1))
    assert ny(2027, 1, 4, 9, 35) in got
    assert ny(2027, 2, 1, 9, 35) in got
    assert ny(2027, 5, 3, 9, 35) in got
    assert len(got) == 5


def test_fixed_time_outside_session_has_no_slot():
    assert day_slots(market_days("x", time(9, 0), time(16, 0)), 2027, 1, 4) == []
    assert day_slots(market_days("x", time(9, 30)), 2027, 1, 4) == [ny(2027, 1, 4, 9, 30)]


def test_slots_are_sorted_aware_and_half_open():
    s = market_days("d", time(15, 0), time(9, 45))
    got = slots(s, CAL, ny(2027, 1, 4, 9, 45), ny(2027, 1, 5, 9, 45))
    assert got == [ny(2027, 1, 4, 9, 45), ny(2027, 1, 4, 15, 0)]
    assert all(g.tzinfo is not None for g in got)


def test_slots_need_aware_bounds():
    with pytest.raises(ValueError):
        slots(market_days("d", time(9, 45)), CAL, datetime(2027, 1, 4), ny(2027, 1, 5))
    with pytest.raises(ValueError):
        slots(market_days("d", time(9, 45)), CAL, ny(2027, 1, 4), datetime(2027, 1, 5))


def test_calendar_error_outside_covered_years_propagates():
    with pytest.raises(ValueError, match="covered years"):
        slots(market_days("d", time(9, 45)), CAL, ny(2028, 1, 3), ny(2028, 1, 5))


@pytest.mark.parametrize("make, error", [
    (lambda: market_days("", time(9, 45)), ValueError),
    (lambda: market_days(5, time(9, 45)), TypeError),
    (lambda: market_days("d"), ValueError),
    (lambda: market_days("d", "09:45"), TypeError),
    (lambda: market_days("d", datetime(2027, 1, 4, 9, 45)), TypeError),
    (lambda: market_days("d", time(9, 45, 1)), ValueError),
    (lambda: market_days("d", time(9, 45, 0, 1)), ValueError),
    (lambda: market_days("d", time(9, 45, tzinfo=UTC)), ValueError),
    (lambda: weekly("", time(9, 35)), ValueError),
    (lambda: weekly("w", time(9, 35, 30)), ValueError),
    (lambda: weekly("w", None), TypeError),
    (lambda: monthly("m", time(9, 35, tzinfo=NEW_YORK)), ValueError),
    (lambda: monthly(None, time(9, 35)), TypeError),
    (lambda: market_interval("s", 0), ValueError),
    (lambda: market_interval("s", -5), ValueError),
    (lambda: market_interval("s", True), TypeError),
    (lambda: market_interval("s", 5.0), TypeError),
    (lambda: market_interval("", 5), ValueError),
    (lambda: every_day("c", 7), ValueError),
    (lambda: every_day("c", 0), ValueError),
    (lambda: every_day("c", False), TypeError),
    (lambda: every_day("c", "30"), TypeError),
    (lambda: Schedule("x", "hourly"), ValueError),
])
def test_validation(make, error):
    with pytest.raises(error):
        make()


def test_schedule_is_frozen():
    s = market_days("d", time(9, 45))
    with pytest.raises(AttributeError):
        s.name = "other"


def test_new_york_bounds_in_repeated_hour_compare_by_real_time():
    s = every_day("c", 30)
    start = datetime(2027, 11, 7, 1, 30, fold=1, tzinfo=NEW_YORK)  # 06:30Z
    end = ny(2027, 11, 7, 2, 30)  # 07:30Z
    assert slots(s, CAL, start, end) == [utc(2027, 11, 7, 7, 0)]
    assert slots(s, CAL, start, end) == slots(s, CAL, start.astimezone(UTC), end.astimezone(UTC))
    end = datetime(2027, 11, 7, 1, 0, fold=1, tzinfo=NEW_YORK)  # 06:00Z
    expected = [utc(2027, 11, 7, 4, 0), utc(2027, 11, 7, 4, 30), utc(2027, 11, 7, 5, 0), utc(2027, 11, 7, 5, 30)]
    assert slots(s, CAL, ny(2027, 11, 7), end) == expected
