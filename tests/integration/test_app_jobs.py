"""
test_app_jobs.py
Integration tests for one tick of the app: strategies, calendar, premarket job, watchlist, status messages and the
cycle, each retried until it works and alerted once on break and once on recovery
"""

#Standard Library
from datetime import date, timedelta

#Third Party Libraries
import pyodbc

#Local Imports
from app.jobs import tick
from app_samples import (WEDNESDAY, AppBroker, CalendarSource, Connector, CycleRecorder, at, bot_state, criticals,
                         events, routines, services)
from cycle_samples import Notes
from engine_samples import CALENDAR, ny
from execution import BrokerUnavailable
from risk_samples import add_strategy
from watchlist import build_watchlist

DOWN = pyodbc.OperationalError("08001", "TCP Provider: No connection could be made")

def test_tick_before_the_open_loads_strategies_and_the_calendar_but_runs_no_cycle(bot_conn):
    """Load the strategies and the calendar on the first tick; before the open no cycle or watchlist runs"""
    state, cycle = bot_state(), CycleRecorder()

    tick(state, services(bot_conn, cycle=cycle), at("08:00"))

    assert (sorted(state.runnable), state.calendar == CALENDAR, cycle.inputs, state.watchlist) == (
        ["buyer"], True, [], None)

def test_calendar_reaches_back_for_the_strategies_lookback_and_ahead(bot_conn):
    """Ask for the calendar from far enough back for the largest lookback (Buyer: 3 15Min candles = 2 trading
    days = 3 calendar days, plus the margin), through CALENDAR_DAYS_AHEAD"""
    calendar = CalendarSource()

    tick(bot_state(CALENDAR_MARGIN_DAYS=10), services(bot_conn, calendar=calendar), at("08:00"))

    assert calendar.calls == [(WEDNESDAY - timedelta(days=3 + 10), WEDNESDAY + timedelta(days=40))]

def test_skipped_strategy_is_alerted_at_load(bot_conn):
    """Send the skip alert for a strategy whose row doesn't match its class, and keep the others"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    bot_conn.execute("REVERT; UPDATE strategies SET time_frame = '1Hour' WHERE strategy = 'buyer'; "
                     "EXECUTE AS USER = 'test_bot';")
    notes, state = Notes(), bot_state()

    tick(state, services(bot_conn, notes=notes), at("08:00"))

    assert state.runnable == {}
    assert any("strategy(s) skipped at startup" in message for message in criticals(notes))

def test_failed_strategy_load_is_retried_alerted_once_and_recovered(bot_conn):
    """Alert once while the strategies can't load, keep ticking (exits run with no strategies), and alert when
    they load"""
    notes, state, cycle = Notes(), bot_state(), CycleRecorder()
    connect = Connector(bot_conn, errors=[DOWN, DOWN])
    run = services(bot_conn, notes=notes, connect=connect, cycle=cycle)

    tick(state, run, at("10:00"))
    tick(state, run, at("10:01"))
    tick(state, run, at("10:02"))

    alerts = [message for message in criticals(notes) if "strateg" in message.lower()]
    assert len(alerts) == 2
    assert alerts[0].startswith("Couldn't load the strategies") and alerts[1].startswith("Strategies loaded")
    assert [inputs.runnable for inputs in cycle.inputs][0] == {}
    assert sorted(cycle.inputs[-1].runnable) == ["buyer"]

def test_failed_step_is_recorded_in_bot_events_once(bot_conn):
    """Save one job_failed row when a step breaks and one job_recovered row when it works again"""
    run = services(bot_conn, calendar=CalendarSource(errors=[RuntimeError("no answer"), RuntimeError("no answer")]))
    state = bot_state()

    for minute in ("08:00", "08:01", "08:02"):
        tick(state, run, at(minute))

    assert (len(events(bot_conn, "job_failed")), len(events(bot_conn, "job_recovered"))) == (1, 1)
    assert events(bot_conn, "job_failed")[0].startswith("calendar:")

def test_no_calendar_means_no_cycle_until_it_comes_back(bot_conn):
    """Run no cycle while the calendar can't be fetched, then run one on the tick it comes back"""
    cycle, notes = CycleRecorder(), Notes()
    run = services(bot_conn, notes=notes, cycle=cycle, calendar=CalendarSource(errors=[RuntimeError("timeout")]))
    state = bot_state()

    tick(state, run, at("10:00"))
    first = len(cycle.inputs)
    tick(state, run, at("10:01"))

    assert (first, len(cycle.inputs)) == (0, 1)
    assert [message.split(":")[0] for message in criticals(notes)] == ["Couldn't fetch the trading calendar",
                                                                      "The trading calendar is back"]

def test_empty_calendar_counts_as_a_failure(bot_conn):
    """Treat an empty calendar answer as a failure, not as a market that never opens"""
    run = services(bot_conn, calendar=lambda client, start, end: {})
    state = bot_state()

    tick(state, run, at("10:00"))

    assert state.calendar is None

def test_premarket_job_refreshes_the_calendar_and_syncs_tradable_once_a_day(bot_conn):
    """At 09:00 New York refresh a calendar fetched the day before and sync tradable tickers, once that day"""
    calendar, broker = CalendarSource(), AppBroker()
    run = services(bot_conn, calendar=calendar, broker=broker)
    state = bot_state(PREMARKET_JOB_TIME="09:00")
    tick(state, run, ny("2026-11-24 20:00").to_pydatetime())

    for minute in ("08:59", "09:00", "09:01"):
        tick(state, run, at(minute))

    assert (len(calendar.calls), state.calendar_day, broker.tradable_calls) == (2, WEDNESDAY, 2)

def test_tradable_sync_that_fails_is_tried_again(bot_conn):
    """Try the tradable sync again on the next tick when Alpaca didn't answer"""
    broker = AppBroker(error=BrokerUnavailable("timeout"))
    run, state = services(bot_conn, broker=broker), bot_state()

    tick(state, run, at("09:00"))
    broker.error = None
    tick(state, run, at("09:01"))
    tick(state, run, at("09:02"))

    assert state.done["tradable"] == WEDNESDAY

def test_watchlist_is_built_at_the_open_and_announced_once(bot_conn):
    """Screen and save the watchlist on the first open tick, send it to routine, and not screen again that day"""
    screens, notes, cycle = [], Notes(), CycleRecorder()
    run = services(bot_conn, notes=notes, cycle=cycle, screen=lambda: screens.append(1) or ["MSFT"])
    state = bot_state()

    tick(state, run, at("09:29"))
    tick(state, run, at("09:30"))
    tick(state, run, at("09:31"))

    assert (len(screens), state.watchlist_day, cycle.inputs[-1].watchlist) == (1, WEDNESDAY, ["MSFT"])
    assert sum("Watchlist" in message for message in routines(notes)) == 1

def test_restart_reuses_the_watchlist_saved_today(bot_conn):
    """Rebuild today's watchlist from the database after a restart instead of screening again"""
    build_watchlist(bot_conn, ["MSFT", "AAPL"], WEDNESDAY, "biggest-gainers", 3, 20)
    screens, notes = [], Notes()
    run = services(bot_conn, notes=notes, screen=lambda: screens.append(1) or ["TSLA"])
    state = bot_state()

    tick(state, run, at("11:00"))

    assert (screens, state.watchlist) == ([], ["MSFT", "AAPL"])
    assert any(message.startswith("Watchlist restored") for message in routines(notes))

def test_failed_watchlist_lets_the_cycle_run_on_held_tickers_and_is_retried(bot_conn):
    """Run the cycle with an empty watchlist while it can't be built, alert once, and build it on a later tick"""
    attempts, notes, cycle = [], Notes(), CycleRecorder()

    def screen():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("FMP down")
        return ["MSFT"]

    run, state = services(bot_conn, notes=notes, cycle=cycle, screen=screen), bot_state()
    for minute in ("09:30", "09:31", "09:32"):
        tick(state, run, at(minute))

    assert [inputs.watchlist for inputs in cycle.inputs] == [[], [], ["MSFT"]]
    assert [message.split(":")[0] for message in criticals(notes)] == ["Couldn't build the watchlist",
                                                                      "The watchlist is built"]

def test_yesterdays_watchlist_is_not_used_today(bot_conn):
    """Give the cycle no watchlist from an earlier day while today's can't be built"""
    cycle = CycleRecorder()

    def screen():
        raise RuntimeError("FMP down")

    state = bot_state()
    state.watchlist, state.watchlist_day = ["OLD"], WEDNESDAY - timedelta(days=1)
    tick(state, services(bot_conn, cycle=cycle, screen=screen), at("10:00"))

    assert cycle.inputs[0].watchlist == []

def test_cycle_runs_only_while_the_market_is_open(bot_conn):
    """Run the cycle in regular hours only: not before the open, not at or after the close, not on a weekend"""
    cycle = CycleRecorder()
    run, state = services(bot_conn, cycle=cycle), bot_state()
    times = [at("09:29"), at("09:30"), at("15:59"), at("16:00"), ny("2026-11-21 11:00").to_pydatetime()]

    for now in times:
        tick(state, run, now)

    assert [inputs.now for inputs in cycle.inputs] == [at("09:30"), at("15:59")]

def test_cycle_gets_the_checked_settings_and_the_services(bot_conn):
    """Hand the cycle the startup-checked buy order, priority, plan and profile, the commit and the mode"""
    cycle = CycleRecorder()
    state = bot_state(BUY_ORDER="bogus", STRATEGY_PRIORITY=["buyer"], MARKET_DATA_PLAN="live")

    tick(state, services(bot_conn, cycle=cycle), at("10:00"))

    [inputs] = cycle.inputs
    assert (inputs.buy_order, inputs.strategy_priority, inputs.market_data_plan, inputs.git_commit,
            inputs.trading_mode, inputs.calendar == CALENDAR) == ("strategy_priority", ("buyer",), "live", "c" * 40,
                                                                  "PAPER", True)
    assert inputs.profile == state.settings.profile

def test_open_status_goes_out_once_at_the_first_open_tick(bot_conn):
    """Send one market-open message on the day's first open tick"""
    notes = Notes()
    run, state = services(bot_conn, notes=notes), bot_state()

    for minute in ("09:29", "09:30", "09:31"):
        tick(state, run, at(minute))

    opened = [message for message in routines(notes) if message.startswith("Market open")]
    assert len(opened) == 1 and "closes 16:00 ET" in opened[0]

def test_close_status_goes_out_once_after_a_day_the_bot_saw_open(bot_conn):
    """Send one market-closed message after the close on a day the bot saw open"""
    notes = Notes()
    run, state = services(bot_conn, notes=notes), bot_state()

    for minute in ("15:59", "16:00", "16:01"):
        tick(state, run, at(minute))

    assert sum(message.startswith("Market closed") for message in routines(notes)) == 1

def test_no_close_status_after_a_restart_in_the_evening(bot_conn):
    """Send no market-closed message when the bot starts after the close (it didn't see that session)"""
    notes = Notes()

    tick(bot_state(), services(bot_conn, notes=notes), at("19:00"))

    assert not any(message.startswith("Market closed") for message in routines(notes))

def test_failed_message_report_runs_once_a_day_at_its_time(bot_conn):
    """Run report_failed at NOTIFY_FAILED_REPORT_TIME once a day"""
    reports = []
    run, state = services(bot_conn, reports=reports), bot_state(NOTIFY_FAILED_REPORT_TIME="16:30")

    for minute in ("16:29", "16:30", "16:31"):
        tick(state, run, at(minute))

    assert reports == [1]

def test_priority_names_with_no_strategy_are_logged(bot_conn, caplog):
    """Log STRATEGY_PRIORITY names that no runnable strategy has (they're ignored when ordering)"""
    caplog.set_level("INFO", logger="health")

    tick(bot_state(STRATEGY_PRIORITY=["ghost", "buyer"]), services(bot_conn), at("08:00"))

    assert "STRATEGY_PRIORITY names no runnable strategy: ['ghost']" in caplog.text

def test_bug_in_one_job_does_not_stop_the_others(bot_conn):
    """Keep running the cycle when the tradable sync raises a bug"""
    cycle = CycleRecorder()
    run = services(bot_conn, cycle=cycle, broker=AppBroker(error=KeyError("symbol")))

    tick(bot_state(), run, at("10:00"))

    assert len(cycle.inputs) == 1

def test_open_tick_runs_the_cycle_before_screening(bot_conn):
    """Run the cycle (exits) before the watchlist's screen, so a slow or failing screener never delays exits"""
    order = []
    run = services(bot_conn, cycle=lambda inputs, state: order.append("cycle"),
                   screen=lambda: order.append("screen") or ["MSFT"])

    tick(bot_state(), run, at("09:30"))

    assert order == ["cycle", "screen"]

def test_failed_messages_are_resent_on_ticks_without_a_cycle(bot_conn):
    """Resend failed Discord messages on every tick the cycle didn't run (the cycle resends its own while open)"""
    retries = []
    run, state = services(bot_conn, retries=retries), bot_state()

    for now in (at("08:00"), at("10:00"), at("19:00")):
        tick(state, run, now)

    assert retries == [1, 1]

def session(day: str, close: str = "16:00") -> dict:
    """One trading day's calendar entry, opening 09:30 New York"""
    return {"open": ny(f"{day} 09:30"), "close": ny(f"{day} {close}")}

THANKSGIVING_WEEK = {date(2026, 11, 25): session("2026-11-25"), date(2026, 11, 27): session("2026-11-27", "13:00")}

def test_holiday_and_half_day_follow_the_calendar(bot_conn):
    """Run nothing on Thanksgiving, and on the half day cycle until 13:00 and announce the 13:00 close"""
    cycle, notes, screens = CycleRecorder(), Notes(), []
    run = services(bot_conn, cycle=cycle, notes=notes, calendar=CalendarSource(calendar=THANKSGIVING_WEEK),
                   screen=lambda: screens.append(1) or ["MSFT"])
    state = bot_state()
    times = [ny(text).to_pydatetime() for text in ("2026-11-25 15:59", "2026-11-26 10:00", "2026-11-27 12:59",
                                                   "2026-11-27 13:00", "2026-11-27 13:01")]

    for now in times:
        tick(state, run, now)

    assert [inputs.now for inputs in cycle.inputs] == [times[0], times[2]]
    assert len(screens) == 2
    assert sum(message.startswith("Market open: closes 13:00 ET") for message in routines(notes)) == 1
    assert sum(message.startswith("Market closed at 13:00 ET") for message in routines(notes)) == 1

def test_cycle_starts_at_the_open_in_daylight_saving_time(bot_conn):
    """Start cycling at 09:30 New York in March, which is 13:30 UTC, not 14:30"""
    cycle = CycleRecorder()
    march = {date(2026, 3, 9): session("2026-03-09")}
    run, state = services(bot_conn, cycle=cycle, calendar=CalendarSource(calendar=march)), bot_state()
    before, opened = ny("2026-03-09 09:29").to_pydatetime(), ny("2026-03-09 09:30").to_pydatetime()

    tick(state, run, before)
    tick(state, run, opened)

    assert [inputs.now for inputs in cycle.inputs] == [opened]
    assert opened.hour == 13

def test_evening_ticks_past_utc_midnight_run_nothing_twice(bot_conn):
    """Keep New York's date in the evening (already the next day in UTC): one close message, one report, one sync"""
    notes, reports, screens = Notes(), [], []
    run = services(bot_conn, notes=notes, reports=reports, screen=lambda: screens.append(1) or ["MSFT"])
    state = bot_state(NOTIFY_FAILED_REPORT_TIME="16:30")

    for minute in ("15:59", "16:00", "16:30", "20:00", "23:59"):
        tick(state, run, at(minute))

    assert sum(message.startswith("Market closed") for message in routines(notes)) == 1
    assert (reports, len(screens), state.done["tradable"], state.watchlist_day) == ([1], 1, WEDNESDAY, WEDNESDAY)

def test_failed_calendar_refresh_keeps_the_old_calendar_and_the_cycle_runs(bot_conn):
    """Keep yesterday's calendar when the 09:00 refresh fails, keep cycling on it, alert once and once on recovery"""
    calendar, cycle, notes = CalendarSource(), CycleRecorder(), Notes()
    run, state = services(bot_conn, calendar=calendar, cycle=cycle, notes=notes), bot_state()
    tick(state, run, ny("2026-11-24 20:00").to_pydatetime())
    calendar.errors = [RuntimeError("timeout"), RuntimeError("timeout")]

    for minute in ("09:00", "09:30", "09:31"):
        tick(state, run, at(minute))

    assert [inputs.now for inputs in cycle.inputs] == [at("09:30"), at("09:31")]
    assert state.calendar_day == WEDNESDAY
    assert [message.split(":")[0] for message in criticals(notes)] == ["Couldn't fetch the trading calendar",
                                                                      "The trading calendar is back"]

def test_job_that_fails_again_after_recovering_alerts_again(bot_conn):
    """Alert and record a second outage of the same job after it recovered (alert on change, not once ever)"""
    calls, notes = [], Notes()

    def cycle(inputs, state):
        calls.append(1)
        if len(calls) in (1, 3):
            raise RuntimeError("boom")

    run, state = services(bot_conn, cycle=cycle, notes=notes), bot_state()
    for minute in ("10:00", "10:01", "10:02"):
        tick(state, run, at(minute))

    assert [message.split(":")[0] for message in criticals(notes)] == [
        "The trading cycle failed", "The trading cycle runs again.", "The trading cycle failed"]
    assert (len(events(bot_conn, "job_failed")), len(events(bot_conn, "job_recovered"))) == (2, 1)
