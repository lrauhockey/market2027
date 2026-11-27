from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from marketdata.calendar import MarketCalendar

NY = ZoneInfo("America/New_York")
cal = MarketCalendar()


def ny(*args):
    return datetime(*args, tzinfo=NY)


def test_holidays_are_not_trading_days():
    assert cal.is_trading_day(date(2026, 11, 26)) is False  # Thanksgiving
    assert cal.is_trading_day(date(2027, 7, 5)) is False  # Independence Day observed
    assert cal.is_trading_day(date(2027, 3, 26)) is False  # Good Friday
    assert cal.session(date(2026, 11, 26)) is None


def test_every_listed_holiday_is_closed():
    holidays = [
        date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
        date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
        date(2026, 11, 26), date(2026, 12, 25),
        date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
        date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
        date(2027, 11, 25), date(2027, 12, 24),
    ]
    for day in holidays:
        assert cal.session(day) is None, day


def test_early_close_ends_at_13_00():
    opens, closes = cal.session(date(2026, 11, 27))
    assert opens == ny(2026, 11, 27, 9, 30)
    assert closes == ny(2026, 11, 27, 13, 0)
    assert cal.is_open("stock", ny(2026, 11, 27, 13, 30)) is False
    assert cal.is_open("stock", ny(2026, 11, 27, 12, 59)) is True
    for day in (date(2026, 12, 24), date(2027, 11, 26)):
        assert cal.session(day)[1].time() == time(13, 0)


def test_regular_session_bounds():
    assert cal.is_open("stock", ny(2027, 1, 4, 9, 29)) is False
    assert cal.is_open("stock", ny(2027, 1, 4, 9, 30)) is True
    assert cal.is_open("stock", ny(2027, 1, 4, 15, 59)) is True
    assert cal.is_open("stock", ny(2027, 1, 4, 16, 0)) is False


def test_dst_change_moves_the_utc_open():
    assert cal.session(date(2026, 3, 9))[0].astimezone(UTC) == datetime(2026, 3, 9, 13, 30, tzinfo=UTC)
    assert cal.session(date(2026, 3, 6))[0].astimezone(UTC) == datetime(2026, 3, 6, 14, 30, tzinfo=UTC)


def test_is_open_accepts_utc_times():
    assert cal.is_open("stock", datetime(2026, 3, 9, 13, 30, tzinfo=UTC)) is True
    assert cal.is_open("stock", datetime(2026, 3, 9, 13, 29, tzinfo=UTC)) is False


def test_saturday_closed_for_stocks():
    assert cal.is_trading_day(date(2027, 1, 9)) is False
    assert cal.session(date(2027, 1, 9)) is None
    assert cal.is_open("stock", ny(2027, 1, 9, 11, 0)) is False


def test_crypto_open_on_saturday_and_holiday():
    assert cal.is_open("crypto", ny(2027, 1, 9, 11, 0)) is True
    assert cal.is_open("crypto", ny(2026, 11, 26, 11, 0)) is True


def test_last_day_of_2027_is_a_full_day():
    assert cal.is_trading_day(date(2027, 12, 31)) is True
    assert cal.session(date(2027, 12, 31))[1] == ny(2027, 12, 31, 16, 0)


def test_dates_outside_coverage_raise():
    with pytest.raises(ValueError):
        cal.is_trading_day(date(2028, 1, 3))
    with pytest.raises(ValueError):
        cal.session(date(2025, 12, 31))


def test_naive_time_raises():
    with pytest.raises(ValueError):
        cal.is_open("stock", datetime(2027, 1, 4, 10, 0))
