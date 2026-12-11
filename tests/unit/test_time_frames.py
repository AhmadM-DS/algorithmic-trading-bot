"""
test_time_frames.py
Unit tests for the time frame table and candle times
"""

#Standard Library
from datetime import date, datetime, timezone

#Third Party Libraries
import pytest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

#Local Imports
from config.constants import MARKET_DATA_PROFILES
from data.time_frames import (TIME_FRAMES, to_minutes, kind, fetch_as, to_alpaca,
                              is_allowed, data_now, candle_end, is_closed, latest_close)

def utc(year, month, day, hour, minute=0):
    """Return a UTC time"""
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)

# EST (UTC-5) after Nov 1: 9:30 NY = 14:30 UTC, 13:00 NY = 18:00 UTC, 16:00 NY = 21:00 UTC
CALENDAR = {
    date(2026, 11, 25): {"open": utc(2026, 11, 25, 14, 30), "close": utc(2026, 11, 25, 21)},
    date(2026, 11, 27): {"open": utc(2026, 11, 27, 14, 30), "close": utc(2026, 11, 27, 18)},
}

DELAYED = MARKET_DATA_PROFILES["delayed"]
LIVE = MARKET_DATA_PROFILES["live"]

def test_every_time_frame_has_kind_and_minutes():
    """Give every time frame a kind and minutes"""
    for spec in TIME_FRAMES.values():
        assert spec["kind"] in ("intraday", "built", "session")
        assert spec["minutes"] > 0

def test_built_sources_are_fetchable():
    """Build time frames only from fetchable ones"""
    for time_frame, spec in TIME_FRAMES.items():
        if spec["kind"] == "built":
            assert kind(spec["source"]) != "built", time_frame

def test_every_time_frame_converts_to_alpaca():
    """Convert every time frame to Alpaca's"""
    for time_frame in TIME_FRAMES:
        assert isinstance(to_alpaca(time_frame), TimeFrame)

def test_unknown_time_frame_raises():
    """Raise for an unknown time frame"""
    for function in (to_minutes, kind, fetch_as, to_alpaca):
        with pytest.raises(ValueError, match="2Hour"):
            function("2Hour")

def test_fetch_as():
    """Fetch built time frames from their source"""
    assert fetch_as("15Min") == "15Min"
    assert fetch_as("4Hour") == "30Min"
    assert fetch_as("1Day") == "1Day"

def test_to_alpaca():
    """Convert to Alpaca's time frames"""
    assert to_alpaca("15Min").value == TimeFrame(15, TimeFrameUnit.Minute).value
    assert to_alpaca("1Hour").value == TimeFrame(30, TimeFrameUnit.Minute).value
    assert to_alpaca("1Week").value == TimeFrame(1, TimeFrameUnit.Week).value

def test_is_allowed_by_plan():
    """Allow time frames by data plan"""
    assert not is_allowed("5Min", DELAYED)
    assert is_allowed("15Min", DELAYED)
    assert is_allowed("1Day", DELAYED)
    assert is_allowed("1Min", LIVE)

def test_data_now_subtracts_lag():
    """Move the data clock back by the plan's lag"""
    now = utc(2026, 11, 25, 15)
    assert data_now(now, DELAYED) == utc(2026, 11, 25, 14, 45)
    assert data_now(now, LIVE) == now

def test_intraday_candle_end():
    """End an intraday candle after its minutes"""
    assert candle_end(utc(2026, 11, 25, 15), "15Min", CALENDAR) == utc(2026, 11, 25, 15, 15)

def test_built_candle_end_normal():
    """End a 4Hour candle four hours on"""
    # 9:30-13:30 NY
    assert candle_end(utc(2026, 11, 25, 14, 30), "4Hour", CALENDAR) == utc(2026, 11, 25, 18, 30)

def test_built_candle_end_stops_at_close():
    """Stop a built candle at the close"""
    # 13:30 NY candle ends at the 16:00 close, not 17:30
    assert candle_end(utc(2026, 11, 25, 18, 30), "4Hour", CALENDAR) == utc(2026, 11, 25, 21)

def test_built_candle_end_early_close():
    """Stop a built candle at an early close"""
    # 9:30 NY candle on the day after Thanksgiving ends at the 13:00 close
    assert candle_end(utc(2026, 11, 27, 14, 30), "4Hour", CALENDAR) == utc(2026, 11, 27, 18)

def test_is_closed_at_exact_end():
    """Close a candle exactly at its end"""
    start = utc(2026, 11, 25, 15)
    assert not is_closed(start, "15Min", utc(2026, 11, 25, 15, 14), CALENDAR)
    assert is_closed(start, "15Min", utc(2026, 11, 25, 15, 15), CALENDAR)

def test_latest_close_mid_session_is_the_last_finished_candle():
    """Return 10:00 New York for 15Min candles at 10:07, since the 10:00-10:15 candle is still open"""

    assert latest_close("15Min", utc(2026, 11, 25, 15, 7), CALENDAR) == utc(2026, 11, 25, 15, 0)

@pytest.mark.parametrize("time_frame, as_of, expected", [
    pytest.param("15Min", utc(2026, 11, 25, 15, 15), utc(2026, 11, 25, 15, 15), id="exactly at a candle end"),
    pytest.param("15Min", utc(2026, 11, 27, 14), utc(2026, 11, 25, 21), id="before the open, past the holiday"),
    pytest.param("4Hour", utc(2026, 11, 27, 18, 5), utc(2026, 11, 27, 18), id="half day caps the 4Hour candle"),
    pytest.param("1Day", utc(2026, 11, 27, 15), utc(2026, 11, 25, 21), id="1Day before the close"),
    pytest.param("1Day", utc(2026, 11, 27, 18, 5), utc(2026, 11, 27, 18), id="1Day after the half-day close"),
    pytest.param("1Day", utc(2026, 11, 28, 17), utc(2026, 11, 27, 18), id="1Day on a weekend"),
    pytest.param("1Week", utc(2026, 11, 28, 17), utc(2026, 11, 27, 18), id="1Week on a weekend"),
    pytest.param("15Min", utc(2026, 11, 25, 14), None, id="calendar too short"),
])
def test_latest_close_edges(time_frame, as_of, expected):
    """Find the newest finished candle across exact ends, opens, holidays, half days, sessions and weekends"""

    assert latest_close(time_frame, as_of, CALENDAR) == expected
