"""
test_monitoring_digests.py
Unit tests for the hourly digests' timing: which window of today's session is due, from the open to the close
"""

#Standard Library
from datetime import date

#Third Party Libraries
import pandas as pd

#Local Imports
from monitoring import digest_detail, digest_messages, digest_window, sent_until
from storage.digests import FillCount, SignalCount

def ny(text: str):
    """A New York wall-clock time as a UTC datetime"""
    return pd.Timestamp(text).tz_localize("America/New_York").tz_convert("UTC").to_pydatetime()

def session(day: str, close: str = "16:00") -> dict:
    """One trading day as get_calendar gives it"""
    return {"open": pd.Timestamp(f"{day} 09:30", tz="America/New_York").tz_convert("UTC"),
            "close": pd.Timestamp(f"{day} {close}", tz="America/New_York").tz_convert("UTC")}

CALENDAR = {date(2026, 11, 25): session("2026-11-25"), date(2026, 11, 27): session("2026-11-27", close="13:00")}

def test_first_window_runs_from_the_open_to_the_first_whole_hour():
    """Cover 09:30-10:00 at 10:00, the session's first part hour"""

    window = digest_window(CALENDAR, ny("2026-11-25 10:00"), None, 60)

    assert window == (ny("2026-11-25 09:30"), ny("2026-11-25 10:00"))

def test_window_covers_the_hour_after_the_last_one_sent():
    """Cover 10:00-11:00 at 11:00:30 when the digest up to 10:00 went out"""

    window = digest_window(CALENDAR, ny("2026-11-25 11:00:30"), ny("2026-11-25 10:00"), 60)

    assert window == (ny("2026-11-25 10:00"), ny("2026-11-25 11:00"))

def test_nothing_is_due_until_the_next_boundary():
    """Send nothing at 10:59 when the digest up to 10:00 went out"""

    assert digest_window(CALENDAR, ny("2026-11-25 10:59"), ny("2026-11-25 10:00"), 60) is None

def test_missed_hours_earlier_today_go_out_as_one_window():
    """Cover 10:00-13:00 in one window at 13:05 when the last digest sent ended at 10:00 (a restart, 6.5b D2)"""

    window = digest_window(CALENDAR, ny("2026-11-25 13:05"), ny("2026-11-25 10:00"), 60)

    assert window == (ny("2026-11-25 10:00"), ny("2026-11-25 13:00"))

def test_last_window_ends_at_the_close():
    """Cover 15:00-16:00 after the close, and nothing more once it went out"""

    last = digest_window(CALENDAR, ny("2026-11-25 16:20"), ny("2026-11-25 15:00"), 60)
    after = digest_window(CALENDAR, ny("2026-11-25 18:00"), ny("2026-11-25 16:00"), 60)

    assert (last, after) == ((ny("2026-11-25 15:00"), ny("2026-11-25 16:00")), None)

def test_half_day_ends_at_its_early_close():
    """End the last window at 13:00 on a half day, even hours later"""

    window = digest_window(CALENDAR, ny("2026-11-27 15:00"), ny("2026-11-27 12:00"), 60)

    assert window == (ny("2026-11-27 12:00"), ny("2026-11-27 13:00"))

def test_holiday_and_weekend_have_no_window():
    """Send nothing on Thanksgiving and on a Saturday (no session in the calendar)"""

    assert digest_window(CALENDAR, ny("2026-11-26 12:00"), None, 60) is None
    assert digest_window(CALENDAR, ny("2026-11-28 12:00"), None, 60) is None

def test_before_the_open_nothing_is_due():
    """Send nothing at 09:45, before the first boundary after the open"""

    assert digest_window(CALENDAR, ny("2026-11-25 09:45"), None, 60) is None

def test_digest_sent_on_an_earlier_day_is_never_caught_up():
    """Start today's window at the open when the last digest sent was yesterday's (6.5b D2)"""

    window = digest_window(CALENDAR, ny("2026-11-25 10:00"), ny("2026-11-24 16:00"), 60)

    assert window == (ny("2026-11-25 09:30"), ny("2026-11-25 10:00"))

def test_shorter_windows_follow_digest_minutes():
    """Cover 09:30-09:45 at 09:45 with 15-minute digests"""

    window = digest_window(CALENDAR, ny("2026-11-25 09:47"), None, 15)

    assert window == (ny("2026-11-25 09:30"), ny("2026-11-25 09:45"))

def test_day_long_window_goes_out_once_after_the_close():
    """Cover the whole session after the close with a DIGEST_MINUTES of 1440 (its only boundary is midnight)"""

    window = digest_window(CALENDAR, ny("2026-11-25 16:01"), None, 1440)

    assert window == (ny("2026-11-25 09:30"), ny("2026-11-25 16:00"))

def test_window_on_a_daylight_saving_day_uses_new_york_hours():
    """Cover 09:30-10:00 New York time in summer too (UTC-4, not UTC-5)"""

    calendar = {date(2026, 7, 1): session("2026-07-01")}

    window = digest_window(calendar, ny("2026-07-01 10:00"), None, 60)

    assert window == (ny("2026-07-01 09:30"), ny("2026-07-01 10:00"))

WINDOW = (ny("2026-11-25 10:00"), ny("2026-11-25 11:00"))
ASSETS = {"momentum": "stock", "breakout": "stock", "spreads": "option"}

def test_trades_digest_lists_each_strategys_fills_open_positions_and_rejections():
    """Write one trades message per asset: buys, sells and open positions per strategy, then the signals risk or
    review turned down by skip reason (6.5b D3, D7)"""
    fills = [FillCount("momentum", "day", "buy", 3), FillCount("momentum", "day", "sell", 2),
             FillCount("manual", "day", "sell", 1)]
    signals = [SignalCount("momentum", "day", "buy", "cooldown", 2),
               SignalCount("momentum", "day", "buy", "max_positions", 1)]

    messages = digest_messages("trades", WINDOW, fills, signals, {("momentum", "day"): 1}, ASSETS)

    assert messages == {"day": "Trades 10:00-11:00 ET\n"
                               "manual: 0 buys, 1 sell, 0 open\n"
                               "momentum: 3 buys, 2 sells, 1 open\n"
                               "Not taken: momentum: 2 cooldown, 1 max_positions"}

def test_shadowing_digest_counts_shadow_signals_only():
    """Write the shadowing message from shadow signals; fills and other skip reasons belong to the trades digest"""
    signals = [SignalCount("momentum", "day", "buy", "shadow", 14), SignalCount("momentum", "day", "sell", "shadow", 9),
               SignalCount("momentum", "day", "buy", "cooldown", 2)]

    messages = digest_messages("shadowing", WINDOW, [FillCount("momentum", "day", "buy", 1)], signals, {}, ASSETS)

    assert messages == {"day": "Shadow signals 10:00-11:00 ET\nmomentum: 14 buys, 9 sells"}

def test_each_asset_gets_its_own_message():
    """Route a swing strategy's and an option strategy's rows to their own assets (feed)"""
    fills = [FillCount("momentum", "day", "buy", 1), FillCount("breakout", "swing", "buy", 1),
             FillCount("spreads", "day", "buy", 2)]

    messages = digest_messages("trades", WINDOW, fills, [], {}, ASSETS)

    assert sorted(messages) == ["day", "options", "swing"]
    assert messages["options"] == "Trades 10:00-11:00 ET\nspreads: 2 buys, 0 sells, 0 open"

def test_quiet_window_has_no_message():
    """Write nothing when the window has no fills and no untaken signals, even with positions open (6.5b D2)"""

    assert digest_messages("trades", WINDOW, [], [], {("momentum", "day"): 2}, ASSETS) == {}
    assert digest_messages("shadowing", WINDOW, [], [SignalCount("momentum", "day", "buy", "cooldown", 1)], {},
                           ASSETS) == {}

def test_strategy_not_loaded_is_treated_as_a_stock():
    """Route manual, unknown and retired strategies by holding type as stocks"""

    messages = digest_messages("trades", WINDOW, [FillCount("unknown", "day", "buy", 1)], [], {}, {})

    assert list(messages) == ["day"]

def test_digest_detail_names_the_kind_window_and_assets():
    """Save a readable bot_events detail: kind, New York date and times, assets"""

    detail = digest_detail("trades", WINDOW, ["day", "options"])

    assert detail == "trades 2026-11-25 10:00-11:00 ET: day, options"

def test_sent_until_reads_the_window_end_back():
    """Read the end of the saved window back as UTC, so a restart starts after it (6.5b D2)"""

    assert sent_until("trades 2026-11-25 10:00-13:00 ET: day") == ny("2026-11-25 13:00")

def test_sent_until_of_an_unreadable_detail_is_none():
    """Treat a detail that can't be read as no digest sent (the window starts at the open again)"""

    assert sent_until("trades yesterday") is None
    assert sent_until(None) is None
