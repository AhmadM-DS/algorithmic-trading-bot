"""
test_market_calendar.py
Unit tests for the market calendar and session times
"""

#Standard Library
from datetime import date, datetime, timezone
from types import SimpleNamespace

#Third Party Libraries
import pandas as pd
import pytest

#Local Imports
from data.market_calendar import (get_calendar, is_market_open, last_trading_day, session_times,
                                  trading_days_between, SESSION_TIME_FRAMES)
from data.time_frames import TIME_FRAMES, candle_end

def utc(year, month, day, hour, minute=0):
    """Return a UTC time"""
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)

def alpaca_day(day, close_hour=16):
    """What Alpaca returns: naive New York times"""
    return SimpleNamespace(date=day,
                           open=datetime(day.year, day.month, day.day, 9, 30),
                           close=datetime(day.year, day.month, day.day, close_hour))

class FakeTradingClient:
    """A trading client that returns its calendar days and records each request"""
    def __init__(self, days):
        self.days = days
        self.requests = []

    def get_calendar(self, request):
        self.requests.append(request)
        return self.days

# Thanksgiving week 2026 plus the following Monday: Nov 26 missing, Nov 27 closes at 13:00
THANKSGIVING_DAYS = [alpaca_day(date(2026, 11, 23)), alpaca_day(date(2026, 11, 24)),
                     alpaca_day(date(2026, 11, 25)), alpaca_day(date(2026, 11, 27), close_hour=13),
                     alpaca_day(date(2026, 11, 30))]

@pytest.fixture
def calendar():
    """Return Thanksgiving week's calendar"""
    return get_calendar(FakeTradingClient(THANKSGIVING_DAYS), date(2026, 11, 23), date(2026, 11, 30))

def test_get_calendar_sends_dates():
    """Ask Alpaca for the calendar between the dates"""
    client = FakeTradingClient(THANKSGIVING_DAYS)
    get_calendar(client, date(2026, 11, 23), date(2026, 11, 30))
    assert client.requests[0].start == date(2026, 11, 23)
    assert client.requests[0].end == date(2026, 11, 30)

def test_get_calendar_keys_are_trading_days(calendar):
    """Key the calendar by trading day only"""
    assert list(calendar) == [d.date for d in THANKSGIVING_DAYS]
    assert date(2026, 11, 26) not in calendar

def test_get_calendar_converts_to_utc(calendar):
    """Store the open and close in UTC"""
    # November is EST (UTC-5)
    assert calendar[date(2026, 11, 24)]["open"] == utc(2026, 11, 24, 14, 30)
    assert calendar[date(2026, 11, 24)]["close"] == utc(2026, 11, 24, 21)
    assert calendar[date(2026, 11, 27)]["close"] == utc(2026, 11, 27, 18)

def test_get_calendar_daylight_saving():
    """Convert to UTC across daylight saving"""
    # July is EDT (UTC-4)
    calendar = get_calendar(FakeTradingClient([alpaca_day(date(2026, 7, 1))]), date(2026, 7, 1), date(2026, 7, 1))
    assert calendar[date(2026, 7, 1)]["close"] == utc(2026, 7, 1, 20)

def test_last_trading_day_day(calendar):
    """Return the day itself for a daily candle"""
    assert last_trading_day(date(2026, 11, 25), "1Day", calendar) == date(2026, 11, 25)

def test_last_trading_day_week(calendar):
    """Return the week's last trading day for a weekly candle"""
    assert last_trading_day(date(2026, 11, 23), "1Week", calendar) == date(2026, 11, 27)

def test_last_trading_day_month(calendar):
    """Return the month's last trading day for a monthly candle"""
    assert last_trading_day(date(2026, 11, 1), "1Month", calendar) == date(2026, 11, 30)

def test_last_trading_day_unknown_time_frame(calendar):
    """Raise for a time frame that isn't a session one"""
    with pytest.raises(ValueError, match="15Min"):
        last_trading_day(date(2026, 11, 23), "15Min", calendar)

def test_session_time_frames_match_time_frames_table():
    """List the session time frames as TIME_FRAMES does"""
    session = tuple(name for name, spec in TIME_FRAMES.items() if spec["kind"] == "session")
    assert session == SESSION_TIME_FRAMES

def test_daily_candle_end(calendar):
    """End a daily candle at the day's close"""
    # Alpaca stamps a daily candle at midnight New York (05:00 UTC in November)
    assert candle_end(utc(2026, 11, 25, 5), "1Day", calendar) == utc(2026, 11, 25, 21)

def test_weekly_candle_end_uses_early_close(calendar):
    """End a weekly candle at the week's early close"""
    assert candle_end(utc(2026, 11, 23, 5), "1Week", calendar) == utc(2026, 11, 27, 18)

def test_monthly_candle_end(calendar):
    """End a monthly candle at the month's last close"""
    assert candle_end(utc(2026, 11, 1, 4), "1Month", calendar) == utc(2026, 11, 30, 21)

def test_short_calendar_ends_the_week_early():
    """End the week at the calendar's last day when the calendar is too short"""
    # Why the caller must fetch the calendar past the end of the current month
    short = get_calendar(FakeTradingClient(THANKSGIVING_DAYS[:3]), date(2026, 11, 23), date(2026, 11, 25))
    assert candle_end(utc(2026, 11, 23, 5), "1Week", short) == utc(2026, 11, 25, 21)

def test_trading_days_between_skips_holiday(calendar):
    """List the trading days between two dates, skipping the holiday"""
    assert trading_days_between(date(2026, 11, 24), date(2026, 11, 27), calendar) == [
        date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27)]

def test_trading_days_between_includes_both_ends(calendar):
    """Include both ends"""
    assert trading_days_between(date(2026, 11, 23), date(2026, 11, 23), calendar) == [date(2026, 11, 23)]

def test_trading_days_between_no_trading_days(calendar):
    """Return nothing when no day trades"""
    assert trading_days_between(date(2026, 11, 28), date(2026, 11, 29), calendar) == []

def test_session_times_uses_the_new_york_date():
    """Find Monday's session at 8 PM New York, which is already Tuesday in UTC"""
    calendar = {date(2026, 11, 9): {"open": pd.Timestamp("2026-11-09 14:30", tz="UTC"),
                                    "close": pd.Timestamp("2026-11-09 21:00", tz="UTC")}}

    session_open, session_close = session_times(calendar, datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc))

    assert (session_open, session_close) == (datetime(2026, 11, 9, 14, 30, tzinfo=timezone.utc),
                                             datetime(2026, 11, 9, 21, 0, tzinfo=timezone.utc))

def test_session_times_on_a_closed_day_is_none():
    """Return no session on a day missing from the calendar (a weekend or holiday)"""

    assert session_times({}, datetime(2026, 11, 8, 15, 0, tzinfo=timezone.utc)) == (None, None)

@pytest.mark.parametrize("now, expected", [
    (utc(2026, 11, 25, 14, 30), True),
    (datetime(2026, 11, 25, 20, 59, 59, tzinfo=timezone.utc), True),
    (utc(2026, 11, 25, 21), False),
    (utc(2026, 11, 25, 14, 29), False),
    (utc(2026, 11, 26, 16), False),
    (utc(2026, 11, 27, 17, 59), True),
    (utc(2026, 11, 27, 18), False),
])
def test_market_is_open_from_the_open_up_to_the_close(calendar, now, expected):
    """Count the open but not the close, and know holidays and half days (Nov 26 closed, Nov 27 ends at 13:00)"""

    assert is_market_open(calendar, now) is expected
