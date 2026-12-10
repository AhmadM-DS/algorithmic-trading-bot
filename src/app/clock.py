"""
clock.py
Time rules for the schedule: tick boundaries, daily jobs at an Eastern time, and how far the calendar has to reach
"""

#Standard Library
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import math

#Local Imports
from config.constants import MARKET_TIME_ZONE
from data import trading_days_needed
from errors import UNREADABLE_ERRORS
from ml import feature_candles

NEW_YORK = ZoneInfo(MARKET_TIME_ZONE)
CALENDAR_DAYS_PER_TRADING_DAY = 365 / 250

def utc_now() -> datetime:
    """Return the real time now in UTC

    Returns:
        A timezone-aware datetime
    """
    return datetime.now(timezone.utc)

def next_tick(now: datetime, cycle_seconds: int) -> datetime:
    """Return the next tick: the first multiple of cycle_seconds (counted from the Unix epoch) after now

    Parameters:
        now (datetime): Timezone-aware time
        cycle_seconds (int): CYCLE_SECONDS, above 0

    Returns:
        The next tick, in UTC
    """
    seconds = now.timestamp()
    return datetime.fromtimestamp((math.floor(seconds / cycle_seconds) + 1) * cycle_seconds, tz=timezone.utc)

def ny_date(now: datetime) -> date:
    """Return the New York date of a timezone-aware time

    Parameters:
        now (datetime): Timezone-aware time

    Returns:
        The New York date
    """
    return now.astimezone(NEW_YORK).date()

def daily_due(now: datetime, at: time, last_day: date | None) -> bool:
    """Return True when a once-a-day job should run: its New York time has passed and it hasn't run today

    Parameters:
        now (datetime): Timezone-aware time
        at (time): The job's New York wall-clock time
        last_day (date | None): The New York date it last ran, None if it hasn't run since startup

    Returns:
        True when the job is due
    """
    local = now.astimezone(NEW_YORK)
    return local.time() >= at and local.date() != last_day

def calendar_range(today: date, strategies: list, margin_days: int, days_ahead: int, *, trading_days: int = 0) -> tuple:
    """Return the dates to fetch the trading calendar for

    Back far enough for every strategy's lookback, the features' candles and trading_days.

    A strategy whose time frame is unknown is left out here; load_strategies skips it with its reason.

    Parameters:
        today (date): The New York date
        strategies (list): Strategy instances (TIME_FRAME, LOOKBACK_WINDOW, ASSET_CLASS)
        margin_days (int): CALENDAR_MARGIN_DAYS, extra calendar days for holidays
        days_ahead (int): CALENDAR_DAYS_AHEAD; the week's and month's candles need dates past today
        trading_days (int): Trading days other parts need back from today (the audit's catch-up)

    Returns:
        (start, end) dates
    """
    needed = [trading_days]
    for strategy in strategies:
        try:
            candles = max(strategy.LOOKBACK_WINDOW, feature_candles(strategy.ASSET_CLASS))
            needed.append(trading_days_needed(strategy.TIME_FRAME, candles))
        except UNREADABLE_ERRORS:
            continue
    back = math.ceil(max(needed) * CALENDAR_DAYS_PER_TRADING_DAY) + margin_days
    return today - timedelta(days=back), today + timedelta(days=days_ahead)
