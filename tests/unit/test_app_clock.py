"""
test_app_clock.py
Unit tests for the app's clock: tick boundaries, Eastern daily times across daylight saving, the calendar's range
"""

#Standard Library
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

#Third Party Libraries
import pandas as pd
from pandas.tseries.holiday import (AbstractHolidayCalendar, GoodFriday, Holiday, USLaborDay, USMartinLutherKingJr,
                                    USMemorialDay, USPresidentsDay, USThanksgivingDay, nearest_workday,
                                    sunday_to_monday)
import pytest

#Local Imports
from app.clock import calendar_range, daily_due, next_tick, ny_date
from config.constants import CALENDAR_MARGIN_DAYS
from data import TIME_FRAMES
from data.candles import request_start
from ml import feature_candles

class Holidays(AbstractHolidayCalendar):
    """The days the New York Stock Exchange closes"""
    rules = [Holiday("New Year", month=1, day=1, observance=sunday_to_monday), USMartinLutherKingJr, USPresidentsDay,
             GoodFriday, USMemorialDay, Holiday("Juneteenth", month=6, day=19, observance=nearest_workday),
             Holiday("Independence Day", month=7, day=4, observance=nearest_workday), USLaborDay,
             USThanksgivingDay, Holiday("Christmas", month=12, day=25, observance=nearest_workday)]

CLOSED = set(Holidays().holidays("2023-01-01", "2027-12-31"))
TRADING_DAYS = [day for day in pd.bdate_range("2023-01-01", "2027-12-31") if day not in CLOSED]

def utc(text: str) -> datetime:
    """A UTC time from 'YYYY-MM-DD HH:MM:SS'"""
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)

def strategy(time_frame: str, lookback: int):
    """A stand-in strategy with only what the calendar range reads"""
    return SimpleNamespace(TIME_FRAME=time_frame, LOOKBACK_WINDOW=lookback, ASSET_CLASS="stock")

def test_next_tick_is_the_next_whole_boundary():
    """Land on the next multiple of cycle_seconds, so ticks line up with the clock"""

    assert next_tick(utc("2026-11-30 15:00:12"), 60) == utc("2026-11-30 15:01:00")

def test_next_tick_on_a_boundary_moves_a_whole_cycle():
    """Move a whole cycle from a time already on a boundary, never zero"""

    assert next_tick(utc("2026-11-30 15:01:00"), 60) == utc("2026-11-30 15:02:00")

def test_next_tick_with_a_longer_cycle():
    """Line up on 5-minute boundaries for a 300-second cycle"""

    assert next_tick(utc("2026-11-30 15:03:59"), 300) == utc("2026-11-30 15:05:00")

def test_ny_date_switches_at_new_york_midnight_not_utc():
    """Pick the New York date: 02:00 UTC is still the day before in New York"""

    assert ny_date(utc("2026-12-01 02:00:00")) == date(2026, 11, 30)

def test_daily_job_is_due_once_its_eastern_time_has_passed():
    """Be due at 09:00 New York on a winter day (14:00 UTC), not a minute before"""

    before, at = utc("2026-11-30 13:59:00"), utc("2026-11-30 14:00:00")

    assert (daily_due(before, time(9, 0), None), daily_due(at, time(9, 0), None)) == (False, True)

def test_daily_job_is_not_due_again_the_same_day():
    """Stay quiet once the job ran on today's New York date"""

    assert daily_due(utc("2026-11-30 20:00:00"), time(9, 0), date(2026, 11, 30)) is False

def test_daily_job_keeps_its_eastern_time_across_daylight_saving():
    """Be due at 09:00 New York on both sides of the March change (14:00 UTC before, 13:00 UTC after)"""

    winter = daily_due(utc("2026-03-06 14:00:00"), time(9, 0), None)
    summer_early = daily_due(utc("2026-03-09 12:59:00"), time(9, 0), None)
    summer = daily_due(utc("2026-03-09 13:00:00"), time(9, 0), None)

    assert (winter, summer_early, summer) == (True, False, True)

def test_daily_job_on_the_day_clocks_fall_back():
    """Be due at 09:00 New York on the November change day (14:00 UTC, standard time again)"""

    assert (daily_due(utc("2026-11-01 13:59:00"), time(9, 0), None),
            daily_due(utc("2026-11-01 14:00:00"), time(9, 0), None)) == (False, True)

def test_calendar_range_reaches_back_for_the_largest_lookback():
    """Start far enough back for the strategy needing the most trading days (x 365/250 + margin), end days ahead"""
    today = date(2026, 11, 30)

    start, end = calendar_range(today, [strategy("15Min", 50), strategy("1Day", 50)], margin_days=10, days_ahead=40)

    assert (start, end) == (today - timedelta(days=75 + 10), today + timedelta(days=40))

def test_calendar_range_with_no_strategies_uses_the_margin():
    """Go back only the margin when no strategy needs history"""
    today = date(2026, 11, 30)

    assert calendar_range(today, [], margin_days=10, days_ahead=40)[0] == today - timedelta(days=10)

def test_calendar_range_reaches_back_for_the_trading_days_the_audit_needs():
    """Go back far enough for the audit's catch-up (35 trading days x 365/250 = 52 calendar days, plus the margin) when
    no strategy needs more"""
    today = date(2026, 11, 30)

    start, _ = calendar_range(today, [strategy("15Min", 50)], margin_days=10, days_ahead=40, trading_days=35)

    assert start == today - timedelta(days=52 + 10)

def test_calendar_range_keeps_a_strategy_lookback_larger_than_the_audits():
    """Use the strategy's lookback (75 calendar days, as above) when it's more than the audit's 35 trading days"""
    today = date(2026, 11, 30)

    start, _ = calendar_range(today, [strategy("1Day", 50)], margin_days=10, days_ahead=40, trading_days=35)

    assert start == today - timedelta(days=75 + 10)

def test_calendar_range_skips_a_strategy_with_a_bad_time_frame():
    """Leave out a strategy whose time frame is unknown (load_strategies skips it); the others still count"""
    today = date(2026, 11, 30)

    start, _ = calendar_range(today, [strategy("7Min", 50), strategy("15Min", 50)], margin_days=0, days_ahead=40)

    assert start == today - timedelta(days=5)

def test_calendar_range_reaches_back_for_the_features_candles(use_features):
    """Cover the features' candles on each strategy's time frame (27 daily ones = 28 trading days = 41 calendar
    days) when its own lookback is shorter, or they'd have no row"""
    use_features({"reads_27": None}, candles=27)
    today = date(2026, 11, 30)

    start, _ = calendar_range(today, [strategy("1Day", 5)], margin_days=10, days_ahead=40)

    assert start == today - timedelta(days=41 + 10)

@pytest.mark.parametrize("time_frame", TIME_FRAMES)
def test_calendar_range_covers_the_features_candles_on_every_day_of_a_year(time_frame):
    """Reach far enough back for the features' candles on every trading day of 2026 and 2027, real holidays
    counted"""
    for today in (day for day in TRADING_DAYS if day.year >= 2026):
        start, _ = calendar_range(today.date(), [strategy(time_frame, 3)], margin_days=CALENDAR_MARGIN_DAYS,
                                  days_ahead=40)
        calendar = {day.date(): None for day in TRADING_DAYS if start <= day.date() <= today.date()}

        request_start(today.tz_localize("UTC") + pd.Timedelta(hours=20), time_frame, feature_candles("stock"), calendar)
