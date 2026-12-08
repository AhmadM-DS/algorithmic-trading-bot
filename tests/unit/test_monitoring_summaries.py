"""
test_monitoring_summaries.py
Unit tests for the daily summaries: when each one is due (after the close, once its job finished or at
SUMMARY_LATEST_TIME) and what it says per asset
"""

#Standard Library
from datetime import date, time
from decimal import Decimal

#Third Party Libraries
import pandas as pd

#Local Imports
from monitoring import (LATE, READY, SummaryFacts, summary_day, summary_detail, summary_due, summary_messages)
from storage.digests import DayResult, FillCount, ShadowResult

def ny(text: str):
    """A New York wall-clock time as a UTC datetime"""
    return pd.Timestamp(text).tz_localize("America/New_York").tz_convert("UTC").to_pydatetime()

def session(day: str, close: str = "16:00") -> dict:
    """One trading day as get_calendar gives it"""
    return {"open": pd.Timestamp(f"{day} 09:30", tz="America/New_York").tz_convert("UTC"),
            "close": pd.Timestamp(f"{day} {close}", tz="America/New_York").tz_convert("UTC")}

CALENDAR = {date(2026, 11, 25): session("2026-11-25"), date(2026, 11, 27): session("2026-11-27", close="13:00")}
LATEST = time(18, 0)
WEDNESDAY = date(2026, 11, 25)

def test_summary_is_due_once_its_job_finished_after_the_close():
    """Send at 16:20 when today's audit (or labeler) has run"""

    assert summary_due(CALENDAR, ny("2026-11-25 16:20"), None, True, LATEST) == READY

def test_summary_waits_for_its_job_until_the_latest_time():
    """Wait at 17:59 while the job hasn't finished, and send late at 18:00"""

    assert summary_due(CALENDAR, ny("2026-11-25 17:59"), None, False, LATEST) is None
    assert summary_due(CALENDAR, ny("2026-11-25 18:00"), None, False, LATEST) == LATE

def test_summary_is_never_due_before_the_close():
    """Send nothing while the market is open, even with the job done"""

    assert summary_due(CALENDAR, ny("2026-11-25 15:59"), None, True, LATEST) is None

def test_summary_sent_today_isnt_due_again():
    """Send nothing more once today's summary went out"""

    assert summary_due(CALENDAR, ny("2026-11-25 19:00"), WEDNESDAY, True, LATEST) is None

def test_half_day_summary_follows_its_early_close():
    """Send at 13:20 on a half day once the job ran"""

    assert summary_due(CALENDAR, ny("2026-11-27 13:20"), date(2026, 11, 25), True, LATEST) == READY

def test_no_summary_on_a_holiday():
    """Send nothing on Thanksgiving (no session)"""

    assert summary_due(CALENDAR, ny("2026-11-26 19:00"), None, True, LATEST) is None

FACTS = SummaryFacts(day=WEDNESDAY,
                     fills=[FillCount("momentum", "day", "buy", 2), FillCount("momentum", "day", "sell", 2)],
                     results=[DayResult("momentum", "day", 2, 1, Decimal("8.5000"))],
                     shadow=[ShadowResult("scout", "day", 6, 2, 2, 1, 1, 1, 1, 1)],
                     events=[("job_failed", "digests: down"), ("kill_switch", "Account down 5%")],
                     rate_limit=(150, 45), data_checks={"warn": 2, "bad": 1})

def test_trades_summary_lists_each_strategy_then_the_bot():
    """Write each strategy's fills, closed positions, wins and P/L, then failed jobs, the rate-limit peak, data
    checks and the day's events (6.5b D5)"""

    messages = summary_messages("summary_trades", FACTS, False, {"momentum": "stock"}, {"day"})

    assert messages == {"day": "Daily summary 2026-11-25\n"
                               "momentum: 2 buys, 2 sells; 2 closed, 1 won; P/L 8.50\n"
                               "Rate limit: least 150 calls left, most 45 calls a minute\n"
                               "Data checks: 1 bad, 2 warn\n"
                               "Events:\n- job_failed: digests: down\n- kill_switch: Account down 5%"}

def test_strategy_whose_closed_positions_have_no_pnl_says_so():
    """Write "P/L unknown" when a strategy's closed positions have no realized P/L (a NULL from the view), instead of
    failing the whole summary"""
    facts = FACTS._replace(fills=[], results=[DayResult("momentum", "day", 1, 0, None),
                                              DayResult("momentum", "swing", 1, 1, Decimal("2.0000"))],
                           rate_limit=(None, None), data_checks={}, events=[])

    messages = summary_messages("summary_trades", facts, False, {"momentum": "stock"}, {"day"})

    assert messages["day"] == "Daily summary 2026-11-25\nmomentum: 0 buys, 0 sells; 1 closed, 0 won; P/L unknown"
    assert messages["swing"].endswith("momentum: 0 buys, 0 sells; 1 closed, 1 won; P/L 2.00")

def test_shadow_summary_lists_each_strategys_simulated_outcomes():
    """Write each strategy's shadow buys, wins, losses, waiting, off the list and how they ended (6.5b D5)"""

    messages = summary_messages("summary_shadow", FACTS, False, {"scout": "stock"}, {"day"})

    assert messages == {"day": "Shadow summary 2026-11-25\n"
                               "scout: 6 buys: 2 won, 2 lost, 1 waiting, 1 off the list; exits: 1 take profit, "
                               "1 stop loss, 1 end of day"}

def test_late_summary_says_its_numbers_may_change():
    """End a summary sent at SUMMARY_LATEST_TIME with what isn't finished"""

    trades = summary_messages("summary_trades", FACTS, True, {}, {"day"})["day"]
    shadow = summary_messages("summary_shadow", FACTS, True, {}, {"day"})["day"]

    assert trades.endswith("\nAudit not finished; numbers may change.")
    assert shadow.endswith("\nLabeler not finished; numbers may change.")

def test_quiet_day_still_sends_each_loaded_assets_summary():
    """Send a summary to each loaded strategy's asset on a day with nothing to report"""
    quiet = SummaryFacts(day=WEDNESDAY, fills=[], results=[], shadow=[], events=[], rate_limit=(None, None),
                         data_checks={})

    messages = summary_messages("summary_trades", quiet, False, {}, {"day", "swing"})

    assert messages == {"day": "Daily summary 2026-11-25\nNo trades today.",
                        "swing": "Daily summary 2026-11-25\nNo trades today."}

def test_each_asset_gets_its_own_strategies():
    """Route an option strategy's results to the options summary and keep the bot lines in every summary"""
    facts = FACTS._replace(fills=[FillCount("spreads", "day", "buy", 1)], results=[], events=[],
                           rate_limit=(None, None), data_checks={})

    messages = summary_messages("summary_trades", facts, False, {"spreads": "option"}, {"day"})

    assert messages == {"day": "Daily summary 2026-11-25\nNo trades today.",
                        "options": "Daily summary 2026-11-25\nspreads: 1 buy, 0 sells; 0 closed, 0 won; P/L 0.00"}

def test_summary_detail_names_the_kind_day_and_assets():
    """Save a readable bot_events detail that summary_day reads back"""

    detail = summary_detail("summary_trades", WEDNESDAY, ["day"])

    assert (detail, summary_day(detail)) == ("summary_trades 2026-11-25: day", WEDNESDAY)

def test_summary_day_of_an_unreadable_detail_is_none():
    """Treat a detail that can't be read as no summary sent"""

    assert (summary_day("summary_trades soon"), summary_day(None)) == (None, None)
