"""
test_app_jobs.py
Integration tests for one tick of the app: strategies, calendar, premarket job, watchlist, status messages and the
cycle, each retried until it works and alerted once on break and once on recovery
"""

#Standard Library
from dataclasses import replace
from datetime import date, timedelta

#Third Party Libraries
import pyodbc

#Local Imports
import pytest

from app.jobs import tick
from audit import AuditReport
from app_samples import (WEDNESDAY, AppBroker, CalendarSource, Connector, CycleRecorder, Recorder, at, audit_recorder,
                         bot_state, criticals, events, reminder_recorder, routines, services, warnings)
from cycle_samples import CycleConnection, Notes
from digest_samples import add_fill
from engine_samples import CALENDAR, Buyer, ny
from execution import BrokerUnavailable, unsettled_orders
from risk_samples import add_strategy, ticker_id
from storage.connections import to_db_time
from storage.orders import insert_order
from watchlist import Screened, ScreenerUnavailable, Watchlist, build_watchlist

DOWN = pyodbc.OperationalError("08001", "TCP Provider: No connection could be made")
RUN_0 = {"run_minute": 0, "screener_version": "1.0.0"}
TRADABLE = ("AAPL", "MSFT", "TSLA", "GME")

class LongReader(Buyer):
    """Test-only strategy that reads 2,000 15-minute candles: 78 days x 64 bars = 4,992 rows a ticker"""
    NAME = "long_reader"
    LOOKBACK_WINDOW = 2000

class HalfHourBuyer(Buyer):
    """Test-only strategy on 30-minute candles"""
    NAME = "half_hour_buyer"
    TIME_FRAME = "30Min"

class RoutineDown(Notes):
    """Notes whose routine messages raise, as if Discord's routine channel broke mid-send"""

    def send(self, kind, message, asset=None):
        if kind == "routine":
            raise RuntimeError("routine channel down")
        return super().send(kind, message, asset)

def watchlist_job(**changes):
    """Services for the watchlist tests: Alpaca can trade AAPL, MSFT, TSLA and GME"""
    return {"broker": AppBroker(TRADABLE), **changes}

def headings(notes: Notes) -> list:
    """The heading of every watchlist message sent to routine"""
    return [message.split(":")[0] for message in routines(notes) if message.startswith("Watchlist")]

def test_tick_before_the_open_loads_strategies_and_the_calendar_but_runs_no_cycle(bot_conn):
    """Load the strategies and the calendar on the first tick; before the open no cycle or watchlist runs"""
    state, cycle = bot_state(), CycleRecorder()

    tick(state, services(bot_conn, cycle=cycle), at("08:00"))

    assert (sorted(state.runnable), state.calendar == CALENDAR, cycle.inputs, state.watchlist) == (
        ["buyer"], True, [], None)

def test_calendar_reaches_back_for_the_audit_and_ahead(bot_conn):
    """Ask for the calendar from far enough back for the audit's catch-up (30 days + 5 days of activities = 35
    trading days = 52 calendar days, more than Buyer's 3, plus the margin), through CALENDAR_DAYS_AHEAD"""
    calendar = CalendarSource()

    tick(bot_state(CALENDAR_MARGIN_DAYS=10), services(bot_conn, calendar=calendar), at("08:00"))

    assert calendar.calls == [(WEDNESDAY - timedelta(days=52 + 10), WEDNESDAY + timedelta(days=40))]

def test_skipped_strategy_is_alerted_at_load(bot_conn):
    """Send the skip alert to health (6.5b D8) for a strategy whose row doesn't match its class, and keep the others"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    bot_conn.execute("REVERT; UPDATE strategies SET time_frame = '1Hour' WHERE strategy = 'buyer'; "
                     "EXECUTE AS USER = 'test_bot';")
    notes, state = Notes(), bot_state()

    tick(state, services(bot_conn, notes=notes), at("08:00"))

    assert state.runnable == {}
    assert any("strategy(s) skipped at startup" in message for message in warnings(notes))

def test_skipped_strategy_holding_positions_is_alerted_critical(bot_conn):
    """Send the skip alert to critical when a skipped strategy holds open positions: its sells won't run (6.5b D3)"""
    strategy_id = add_strategy(bot_conn, name="buyer", mode="shadow")
    add_fill(bot_conn, strategy_id, "buy", at("09:45"))
    bot_conn.execute("REVERT; UPDATE strategies SET time_frame = '1Hour' WHERE strategy = 'buyer'; "
                     "EXECUTE AS USER = 'test_bot';")
    notes = Notes()

    tick(bot_state(), services(bot_conn, notes=notes), at("10:00"))

    assert any("its sells won't run" in message for message in criticals(notes))
    assert not any("skipped at startup" in message for message in warnings(notes))

def test_skipped_strategy_with_a_working_buy_is_alerted_critical(bot_conn):
    """Send the skip alert to critical when a skipped strategy has a buy still working: if it fills, the position
    gets no sell signal (6.5c D3)"""
    strategy_id = add_strategy(bot_conn, name="buyer", mode="shadow")
    insert_order(bot_conn, client_order_id="late-buy", side="buy", quantity=5, order_type="market",
                 time_in_force="day", submitted_at=to_db_time(at("09:45")), status="accepted",
                 strategy_id=strategy_id, ticker_id=ticker_id(bot_conn))
    bot_conn.execute("REVERT; UPDATE strategies SET time_frame = '1Hour' WHERE strategy = 'buyer'; "
                     "EXECUTE AS USER = 'test_bot';")
    notes = Notes()

    tick(bot_state(), services(bot_conn, notes=notes), at("10:00"))

    assert any("buy order(s) still working" in message for message in criticals(notes))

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

def test_calendar_reaches_back_for_the_features_candles(bot_conn, use_features):
    """Ask for the calendar far enough back for the features' candles (2000 15Min ones = 78 trading days = 114
    calendar days), or the candle fetch would fail and the strategies would skip"""
    use_features({"reads_2000": None}, candles=2000)
    calendar = CalendarSource()

    tick(bot_state(CALENDAR_MARGIN_DAYS=10), services(bot_conn, calendar=calendar), at("08:00"))

    assert calendar.calls[0][0] == WEDNESDAY - timedelta(days=114 + 10)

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

    assert (len(screens), state.watchlist_day, cycle.inputs[-1].watchlist.tickers) == (1, WEDNESDAY, ("MSFT",))
    assert sum("Watchlist" in message for message in routines(notes)) == 1

def test_cycle_is_told_which_watchlist_tickers_the_screener_found(bot_conn):
    """Pass the cycle today's screener hits, so a feature can tell them from the popular fill"""
    cycle = CycleRecorder()
    run, state = services(bot_conn, cycle=cycle, screen=lambda: ["MSFT"]), bot_state()

    tick(state, run, at("09:30"))
    tick(state, run, at("09:31"))

    assert cycle.inputs[-1].watchlist == Watchlist(("MSFT",), frozenset({"MSFT"}))

def save_runs(conn, *runs):
    """Save today's runs as the open did: MSFT and AAPL at the first, nothing new after"""
    earlier = build_watchlist(conn, ["MSFT", "AAPL"], WEDNESDAY, "biggest-gainers", 3, 20, **RUN_0)
    for run in runs:
        earlier = build_watchlist(conn, [], WEDNESDAY, "biggest-gainers", 3, 20, earlier=earlier, run_minute=run,
                                  screener_version="1.0.0")

def popular(conn, *tickers):
    """Make tickers popular: screened on a day before Wednesday"""
    build_watchlist(conn, list(tickers), WEDNESDAY - timedelta(days=1), "biggest-gainers", 3, 20, **RUN_0)

def failing_screen(attempts: list, fails: int = 1, hits=("MSFT",)):
    """A screen that counts its calls and raises ScreenerUnavailable the first `fails` times"""
    def screen():
        attempts.append(1)
        if len(attempts) <= fails:
            raise ScreenerUnavailable("FMP's 'biggest-gainers' gave no list of gainers (NoneType)")
        return list(hits)
    return screen

def test_restart_keeps_todays_screener_hits(bot_conn):
    """Give the cycle after a restart the hits today's runs screened, from what they saved"""
    save_runs(bot_conn, 15)
    cycle = CycleRecorder()
    run, state = services(bot_conn, broker=AppBroker(TRADABLE), cycle=cycle, screen=lambda: ["TSLA"]), bot_state()

    tick(state, run, at("11:00"))
    tick(state, run, at("11:01"))

    assert cycle.inputs[-1].watchlist.screened == {"MSFT", "AAPL"}

def test_restart_reuses_the_watchlist_saved_today(bot_conn):
    """Rebuild today's watchlist from the database after a restart instead of screening again once every run is done"""
    save_runs(bot_conn, 15)
    screens, notes = [], Notes()
    run = services(bot_conn, broker=AppBroker(TRADABLE), notes=notes, screen=lambda: screens.append(1) or ["TSLA"])
    state = bot_state()

    tick(state, run, at("11:00"))

    assert (screens, state.watchlist.tickers) == ([], ("MSFT", "AAPL"))
    assert any(message.startswith("Watchlist restored") for message in routines(notes))

def test_restart_screens_once_for_the_runs_it_missed(bot_conn):
    """Do one screen, saved as the latest run passed, after a restart that missed the 15-minute run (6.6 D1)"""
    save_runs(bot_conn)
    screens = []
    run = services(bot_conn, broker=AppBroker(TRADABLE), screen=lambda: screens.append(1) or ["TSLA"])
    state = bot_state()

    tick(state, run, at("11:00"))
    tick(state, run, at("11:01"))

    runs = bot_conn.execute("SELECT t.ticker FROM watchlist_history wh JOIN tickers t ON t.ticker_id = wh.ticker_id "
                            "WHERE wh.run_minute = 15").fetchall()
    assert (len(screens), state.watchlist.tickers, [row.ticker for row in runs]) == (1, ("MSFT", "AAPL", "TSLA"),
                                                                                    ["TSLA"])

def test_second_screen_adds_its_new_hits_after_the_opens(bot_conn):
    """Screen again 15 minutes after the open and add the new hits after the open's, announcing the change"""
    answers = iter([["MSFT"], ["TSLA", "MSFT"]])
    screens, notes, cycle = [], Notes(), CycleRecorder()
    screen = lambda: screens.append(1) or next(answers)
    run = services(bot_conn, **watchlist_job(notes=notes, cycle=cycle, screen=screen))
    state = bot_state()

    for minute in ("09:30", "09:44", "09:45", "09:46"):
        tick(state, run, at(minute))

    assert (len(screens), cycle.inputs[-1].watchlist.tickers) == (2, ("MSFT", "TSLA"))
    assert [message.split(":")[0] for message in routines(notes) if message.startswith("Watchlist")] == [
        "Watchlist for 2026-11-25", "Watchlist for 2026-11-25 updated by the 15-minute screen"]

def test_second_screen_that_changes_nothing_sends_no_message(bot_conn):
    """Announce the list only when a later run changed it"""
    notes = Notes()
    run, state = services(bot_conn, broker=AppBroker(TRADABLE), notes=notes, screen=lambda: ["MSFT"]), bot_state()

    for minute in ("09:30", "09:45"):
        tick(state, run, at(minute))

    assert sum(message.startswith("Watchlist") for message in routines(notes)) == 1

def test_failed_screen_leaves_the_popular_fill_until_a_retry_works(bot_conn):
    """Give the cycle the popular fill while the screen fails and add the hits once a retry works (6.6 D3)"""
    popular(bot_conn, "GME")
    cycle = CycleRecorder()
    run, state = services(bot_conn, **watchlist_job(cycle=cycle, screen=failing_screen([]))), bot_state()

    for minute in ("09:30", "09:31", "09:44", "09:45", "09:46"):
        tick(state, run, at(minute))

    assert [inputs.watchlist.tickers for inputs in cycle.inputs] == [(), ("GME",), ("GME",), ("GME",),
                                                                      ("MSFT", "GME")]

def test_failed_screen_waits_the_retry_minutes(bot_conn):
    """Screen again only SCREEN_RETRY_MINUTES after a failed run"""
    attempts = []
    run, state = services(bot_conn, **watchlist_job(screen=failing_screen(attempts))), bot_state()

    for minute in ("09:30", "09:31", "09:44", "09:45", "09:46"):
        tick(state, run, at(minute))

    assert len(attempts) == 2

def test_screen_failing_again_and_again_alerts_health_once_and_once_on_recovery(bot_conn):
    """Alert health once for failed screens that repeat, never critical, and once when a retry works"""
    notes = Notes()
    run, state = services(bot_conn, **watchlist_job(notes=notes, screen=failing_screen([], fails=2))), bot_state()

    for minute in ("09:30", "09:45", "10:00", "10:15"):
        tick(state, run, at(minute))

    assert ([message.split(":")[0] for message in warnings(notes)], criticals(notes)) == (
        ["Couldn't build the watchlist", "The watchlist is built"], [])

def test_failed_second_screen_keeps_the_opens_list_and_retries(bot_conn):
    """Keep the open's list while the 15-minute run fails, announce nothing new, and add its hits on the retry"""
    answers = iter([["MSFT"], ScreenerUnavailable("FMP down"), ["TSLA"]])

    def screen():
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    notes, cycle = Notes(), CycleRecorder()
    run, state = services(bot_conn, **watchlist_job(notes=notes, cycle=cycle, screen=screen)), bot_state()

    for minute in ("09:30", "09:45", "09:46"):
        tick(state, run, at(minute))
    runs_while_failing = state.screen_runs
    for minute in ("10:00", "10:01"):
        tick(state, run, at(minute))

    assert (cycle.inputs[2].watchlist.tickers, runs_while_failing) == (("MSFT",), {0})
    assert (cycle.inputs[-1].watchlist.tickers, headings(notes)) == (
        ("MSFT", "TSLA"), ["Watchlist for 2026-11-25", "Watchlist for 2026-11-25 updated by the 15-minute screen"])

def test_failed_save_commits_nothing_and_waits_to_retry(bot_conn):
    """Commit nothing but the heartbeat when the run's save fails (hits and run row stay together), and retry later"""
    connect = Connector(bot_conn)
    connect.conn = CycleConnection(bot_conn, "INSERT INTO bot_events", DOWN)
    run, state = services(bot_conn, **watchlist_job(connect=connect, screen=lambda: ["MSFT"])), bot_state()
    tick(state, run, at("09:29"))
    before = connect.conn.commits

    tick(state, run, at("09:30"))

    assert (connect.conn.commits - before, state.screen_runs, state.screen_retry_at) == (1, frozenset(), at("09:45"))

def test_new_day_screens_again_after_yesterdays_runs(bot_conn):
    """Start a new day fresh: yesterday's runs, retry time and announced list don't carry over"""
    screens, notes = [], Notes()
    run = services(bot_conn, **watchlist_job(notes=notes, screen=lambda: screens.append(1) or ["MSFT"]))
    state = bot_state()
    state.watchlist, state.watchlist_day = Watchlist(("MSFT",), frozenset({"MSFT"})), WEDNESDAY - timedelta(days=1)
    state.screen_runs, state.screen_retry_at, state.watchlist_sent = frozenset({0, 15}), at("10:00"), ("MSFT",)

    tick(state, run, at("09:30"))

    assert (len(screens), headings(notes)) == (1, ["Watchlist for 2026-11-25"])

def test_announce_that_fails_doesnt_hide_the_screens_error(bot_conn):
    """Alert the screen's own error when the popular-only announcement also fails to send"""
    notes = RoutineDown()
    run, state = services(bot_conn, **watchlist_job(notes=notes, screen=failing_screen([], fails=9))), bot_state()

    tick(state, run, at("09:30"))

    assert [message.split(":")[1].strip() for message in warnings(notes)] == ["ScreenerUnavailable"]

def test_failed_screen_with_no_popular_fill_announces_an_empty_list(bot_conn):
    """Say the list is empty while the screen fails on a day with no popular tickers"""
    notes = Notes()
    run, state = services(bot_conn, **watchlist_job(notes=notes, screen=failing_screen([], fails=9))), bot_state()

    tick(state, run, at("09:30"))

    assert [message for message in routines(notes) if message.startswith("Watchlist")] == [
        "Watchlist for 2026-11-25, popular fill only until the screener works: 0 tickers: none"]

def test_mostly_failed_screen_alerts_health_once_and_recovers_on_a_clean_run(bot_conn):
    """Alert health once when more than half the candidates checked failed, and once when a run is clean again"""
    answers = iter([Screened(("MSFT",), {"yfinance": 3}, 4), Screened(("TSLA",), {}, 2)])
    notes = Notes()
    run, state = services(bot_conn, **watchlist_job(notes=notes, screen=lambda: next(answers))), bot_state()

    for minute in ("09:30", "09:45"):
        tick(state, run, at(minute))

    assert [message.split(":")[0] for message in warnings(notes)] == ["Screener run 0", "Screener runs are clean again"]

def test_run_that_checked_nothing_doesnt_clear_the_screen_alert(bot_conn):
    """Keep the screen alert open after a run with no candidate to check: it didn't show yfinance works again"""
    answers = iter([Screened(("MSFT",), {"yfinance": 3}, 4), Screened((), {}, 0)])
    notes = Notes()
    run, state = services(bot_conn, **watchlist_job(notes=notes, screen=lambda: next(answers))), bot_state()

    for minute in ("09:30", "09:45"):
        tick(state, run, at(minute))

    assert [message.split(":")[0] for message in warnings(notes)] == ["Screener run 0"]

def test_next_days_restore_doesnt_clear_a_screen_failure(bot_conn):
    """Send no recovery when only the next day's restore worked: the screener hasn't worked since it failed"""
    notes = Notes()
    run = services(bot_conn, **watchlist_job(notes=notes, calendar=CalendarSource(calendar=THANKSGIVING_WEEK),
                                             screen=failing_screen([], fails=99)))
    state = bot_state(SCREEN_RUN_MINUTES=(5, 30))

    for text in ("2026-11-25 09:35", "2026-11-27 09:30"):
        tick(state, run, ny(text).to_pydatetime())

    assert [message.split(":")[0] for message in warnings(notes)] == ["Couldn't build the watchlist"]

def test_screen_that_ran_out_of_time_alerts_health(bot_conn):
    """Alert health when a run left candidates unchecked at its time limit"""
    notes = Notes()
    run = services(bot_conn, **watchlist_job(notes=notes, screen=lambda: Screened(("MSFT",), {"out_of_time": 5}, 1)))

    tick(bot_state(), run, at("09:30"))

    assert [message.split(":")[0] for message in warnings(notes)] == ["Screener run 0"]

def test_screen_without_the_tradable_list_says_so(bot_conn):
    """Name the skipped tradable filter in the run's row when Alpaca didn't answer for its list"""
    broker = AppBroker(TRADABLE, error=BrokerUnavailable("timeout"))
    run = services(bot_conn, broker=broker, screen=lambda: ["MSFT"])

    tick(bot_state(), run, at("09:30"))

    assert events(bot_conn, "watchlist_screened") == [
        "2026-11-25 run 0: 1 hits, skipped tradable filter, screener 1.0.0"]

def test_failed_restore_is_tried_again_before_any_screen(bot_conn):
    """Restore on the next tick when the database was down, so the open's saved run isn't screened again"""
    save_runs(bot_conn)
    screens = []
    connect = Connector(bot_conn)
    run = services(bot_conn, **watchlist_job(connect=connect, screen=lambda: screens.append(1) or ["TSLA"]))
    state = bot_state()
    tick(state, run, at("09:29"))
    connect.errors = [DOWN]

    tick(state, run, at("09:30"))
    restored_at_the_open = state.watchlist_day
    tick(state, run, at("09:31"))

    assert (restored_at_the_open, screens, state.screen_runs, state.watchlist.tickers) == (
        None, [], {0}, ("MSFT", "AAPL"))

def test_later_screens_reuse_todays_tradable_list(bot_conn):
    """Ask Alpaca for its tradable list once a day, not again for each screen"""
    broker = AppBroker(TRADABLE)
    run, state = services(bot_conn, broker=broker, screen=lambda: ["MSFT"]), bot_state()

    for minute in ("09:30", "09:45"):
        tick(state, run, at(minute))

    assert broker.tradable_calls == 1

def test_failed_screen_announces_the_popular_fill_once(bot_conn):
    """Send the popular-only list to routine once while the screen fails"""
    popular(bot_conn, "GME")
    notes = Notes()
    run, state = services(bot_conn, **watchlist_job(notes=notes, screen=failing_screen([], fails=9))), bot_state()

    for minute in ("09:30", "09:31", "09:45"):
        tick(state, run, at(minute))

    assert [message for message in routines(notes) if message.startswith("Watchlist")] == [
        "Watchlist for 2026-11-25, popular fill only until the screener works: 1 tickers: GME"]

def test_screen_retries_stop_at_the_last_buy_time(bot_conn):
    """Stop retrying a failing screen from the last buy time (30 minutes before the close for day trades)"""
    attempts = []
    run, state = services(bot_conn, **watchlist_job(screen=failing_screen(attempts, fails=99))), bot_state()

    for minute in ("09:30", "15:29", "15:30", "15:45"):
        tick(state, run, at(minute))

    assert len(attempts) == 2

def test_start_after_the_last_buy_time_does_not_screen(bot_conn):
    """Build the list from the popular fill without screening on a start after the last buy time"""
    popular(bot_conn, "GME")
    screens = []
    run, state = services(bot_conn, **watchlist_job(screen=lambda: screens.append(1) or ["MSFT"])), bot_state()

    tick(state, run, at("15:45"))

    assert (screens, state.watchlist.tickers) == ([], ("GME",))

@pytest.mark.parametrize("enabled", [["swing"], []])
def test_screens_run_until_the_close_without_a_last_buy_time(bot_conn, monkeypatch, enabled):
    """Screen up to the close when no enabled holding type has a last buy time (swing has none)"""
    monkeypatch.setattr("app.jobs.ENABLED_HOLDING_TYPES", enabled)
    screens = []
    run, state = services(bot_conn, **watchlist_job(screen=lambda: screens.append(1) or ["MSFT"])), bot_state()

    tick(state, run, at("15:45"))

    assert len(screens) == 1

@pytest.mark.parametrize("minute, screened", [("15:47", 1), ("15:48", 0)])
def test_screens_stop_before_the_end_of_day_close(bot_conn, monkeypatch, minute, screened):
    """Screen with day and swing on only while a whole screen (30 s and a 120 s lookup) ends before the 15:50 sweep"""
    monkeypatch.setattr("app.jobs.ENABLED_HOLDING_TYPES", ["day", "swing"])
    screens = []
    run, state = services(bot_conn, **watchlist_job(screen=lambda: screens.append(1) or ["MSFT"])), bot_state()

    tick(state, run, at(minute))

    assert len(screens) == screened

def test_skipped_candidates_are_shown_and_recorded(bot_conn):
    """Name the candidates the screen skipped in the routine message and the run's watchlist_screened row"""
    notes = Notes()
    run = services(bot_conn, **watchlist_job(notes=notes, screen=lambda: Screened(("MSFT",), {"yfinance": 2})))

    tick(bot_state(), run, at("09:30"))

    assert any("skipped yfinance 2" in message for message in routines(notes))
    assert events(bot_conn, "watchlist_screened") == ["2026-11-25 run 0: 1 hits, skipped yfinance 2, screener 1.0.0"]

def test_yesterdays_watchlist_is_not_used_today(bot_conn):
    """Give the cycle no watchlist from an earlier day while today's can't be built"""
    cycle = CycleRecorder()
    state = bot_state()
    state.watchlist, state.watchlist_day = Watchlist(("OLD",), frozenset({"OLD"})), WEDNESDAY - timedelta(days=1)

    tick(state, services(bot_conn, **watchlist_job(cycle=cycle, screen=failing_screen([], fails=9))), at("10:00"))

    assert cycle.inputs[0].watchlist == Watchlist()

def test_data_budget_over_the_limit_caps_the_tickers_and_alerts(bot_conn):
    """Cap the watchlist to what fits the plan's data calls, record it and alert critical once (APP-12, 6.6 D4)"""
    notes = Notes()
    run = services(bot_conn, broker=AppBroker(TRADABLE), notes=notes, screen=lambda: ["MSFT", "TSLA"])
    state = bot_state()
    state.settings = replace(state.settings, data_max_calls=1)

    tick(state, run, at("09:30"))

    assert state.watchlist.tickers == ()
    assert [message.split(":")[0] for message in criticals(notes)] == ["Data API budget"]
    assert len(events(bot_conn, "data_budget_capped")) == 1

def test_data_budget_cap_is_alerted_again_after_a_restart(bot_conn):
    """Alert the cap at every start, like a bad setting: it holds until the settings change"""
    notes = Notes()
    run = services(bot_conn, **watchlist_job(notes=notes))

    for _ in range(2):
        tick(replace_limit(bot_state(), 1), run, at("09:00"))

    assert [message.split(":")[0] for message in criticals(notes)] == ["Data API budget", "Data API budget"]

def replace_limit(state, limit):
    """The state with the plan's data_max_calls changed"""
    state.settings = replace(state.settings, data_max_calls=limit)
    return state

def test_data_budget_reads_each_time_frames_longest_and_leaves_room_for_held_tickers(bot_conn):
    """Fit 7 tickers in 11 calls: 15Min x 2,000 for 7 + 10 held + SPY is 9 pages, 30Min 1 and the prices 1"""
    run = services(bot_conn, **watchlist_job(strategies=[Buyer(), LongReader(), HalfHourBuyer()]))
    state = replace_limit(bot_state(), 11)

    tick(state, run, at("09:00"))

    assert state.max_tickers == 7

def test_partial_cap_limits_the_list_and_its_restore(bot_conn):
    """Keep only the tickers that fit (1 at 7 calls) in the screened list and in the list restored after a restart"""
    run = services(bot_conn, **watchlist_job(strategies=[LongReader()], screen=lambda: ["MSFT", "TSLA"]))
    state, restarted = replace_limit(bot_state(), 7), replace_limit(bot_state(), 7)

    tick(state, run, at("09:30"))
    tick(restarted, run, at("09:40"))

    assert (state.watchlist.tickers, restarted.watchlist.tickers) == (("MSFT",), ("MSFT",))

def test_budget_step_that_fails_leaves_the_strategies_running_and_is_tried_again(bot_conn, monkeypatch):
    """Run the strategies while the budget step fails, alert it once, and cap the list once a retry works"""
    calls = []

    def feature_candles(asset_class):
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("features not ready")
        return 0

    monkeypatch.setattr("app.jobs.feature_candles", feature_candles)
    notes = Notes()
    run, state = services(bot_conn, notes=notes), replace_limit(bot_state(), 1)

    tick(state, run, at("09:00"))
    loaded, uncapped = sorted(state.runnable), state.max_tickers
    tick(state, run, at("09:01"))

    assert (loaded, uncapped, state.max_tickers) == (["buyer"], None, 0)
    assert [message.split(":")[0] for message in warnings(notes)] == ["Couldn't work out the data API budget",
                                                                     "The data API budget is worked out"]
    assert ([message.split(":")[0] for message in criticals(notes)],
            len(events(bot_conn, "data_budget_capped"))) == (["Data API budget"], 1)

def test_late_cap_trims_todays_list_to_the_most_that_fit(bot_conn):
    """Cut today's list to the cap (1 at 7 calls) when the strategies load after it was built, and say so once"""
    notes = Notes()
    connect = Connector(bot_conn, errors=[DOWN])
    run = services(bot_conn, **watchlist_job(notes=notes, connect=connect, strategies=[LongReader()],
                                             screen=lambda: ["MSFT", "TSLA", "GME"]))
    state = replace_limit(bot_state(), 7)

    for minute in ("09:30", "09:31", "09:32"):
        tick(state, run, at(minute))

    assert (state.watchlist.tickers, state.watchlist.screened) == (("MSFT",), {"MSFT"})
    assert headings(notes) == ["Watchlist for 2026-11-25",
                               "Watchlist for 2026-11-25 cut to 1 tickers by the data API budget"]

def test_trim_during_a_retry_wait_sends_no_recovery(bot_conn):
    """Keep the watchlist alert open while a failed screen waits to retry, even when a late cap cuts the list"""
    popular(bot_conn, "GME", "AAPL")
    notes = Notes()
    connect = Connector(bot_conn, errors=[DOWN])
    run = services(bot_conn, **watchlist_job(notes=notes, connect=connect, screen=failing_screen([], fails=9)))
    state = replace_limit(bot_state(), 1)

    for minute in ("09:30", "09:31"):
        tick(state, run, at(minute))

    assert (state.watchlist.tickers, [message.split(":")[0] for message in warnings(notes)]) == (
        (), ["Couldn't build the watchlist"])

def test_data_budget_under_the_limit_keeps_every_ticker(bot_conn):
    """Keep MAX_TICKERS and send nothing when the busiest minute fits the plan's data calls"""
    notes = Notes()
    run = services(bot_conn, broker=AppBroker(TRADABLE), notes=notes, screen=lambda: ["MSFT", "TSLA"])
    state = bot_state()

    tick(state, run, at("09:30"))

    assert (state.watchlist.tickers, criticals(notes), events(bot_conn, "data_budget_capped")) == (
        ("MSFT", "TSLA"), [], [])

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

def test_cycle_gets_the_checked_orders_probe_seconds(bot_conn):
    """Hand the cycle ORDERS_PROBE_SECONDS from the startup-checked settings, for the probe's query timeout"""
    cycle = CycleRecorder()

    tick(bot_state(ORDERS_PROBE_SECONDS=4), services(bot_conn, cycle=cycle), at("10:00"))

    assert [inputs.orders_probe_seconds for inputs in cycle.inputs] == [4]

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
    times = [ny(text).to_pydatetime() for text in ("2026-11-25 15:59", "2026-11-26 10:00", "2026-11-27 09:30",
                                                   "2026-11-27 12:59", "2026-11-27 13:00", "2026-11-27 13:01")]

    for now in times:
        tick(state, run, now)

    assert [inputs.now for inputs in cycle.inputs] == [times[0], times[2], times[3]]
    assert len(screens) == 1
    assert sum(message.startswith("Market open: closes 13:00 ET") for message in routines(notes)) == 1
    assert sum(message.startswith("Market closed at 13:00 ET") for message in routines(notes)) == 1

def test_half_day_screens_stop_30_minutes_before_its_close(bot_conn):
    """Stop retrying a failing screen at 12:30 on a day that closes at 13:00"""
    attempts = []
    run = services(bot_conn, **watchlist_job(calendar=CalendarSource(calendar=THANKSGIVING_WEEK),
                                             screen=failing_screen(attempts, fails=99)))
    state = bot_state()

    for text in ("2026-11-27 09:30", "2026-11-27 12:29", "2026-11-27 12:30", "2026-11-27 12:45"):
        tick(state, run, ny(text).to_pydatetime())

    assert len(attempts) == 2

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
    assert (reports, screens, state.done["tradable"], state.watchlist_day) == ([1], [], WEDNESDAY, WEDNESDAY)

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

def audit_times(audit: Recorder) -> list:
    """The time each audit catch-up was called with"""
    return [call["now"] for call in audit.calls]

def test_audit_settles_and_catches_up_first_on_the_first_tick_with_a_calendar(bot_conn):
    """Run the audit catch-up on the first tick after startup, after settling stuck orders and the fill catch-up"""
    order = []
    audit = audit_recorder(order)
    run = services(bot_conn, audit=audit, settle=lambda conn, broker, now: order.append("settle") or [],
                   catch_up=lambda conn, broker, now: order.append("catch_up"))

    tick(bot_state(), run, at("08:00"))

    assert order == ["settle", "catch_up", "audit"]
    assert audit_times(audit) == [at("08:00")]

def test_audit_runs_again_once_at_its_time_after_the_close(bot_conn):
    """Run the audit catch-up again at 16:15 (AUDIT_MINUTES_AFTER_CLOSE after the close), once"""
    audit = audit_recorder()
    run, state = services(bot_conn, audit=audit), bot_state()

    for text in ("08:00", "12:00", "16:14", "16:15", "16:30"):
        tick(state, run, at(text))

    assert audit_times(audit) == [at("08:00"), at("16:15")]

def test_audit_time_follows_the_calendar_on_a_holiday_and_a_half_day(bot_conn):
    """Skip the audit time on Thanksgiving and run it at 13:15 after the half day's 13:00 close"""
    audit = audit_recorder()
    run, state = services(bot_conn, audit=audit, calendar=CalendarSource(calendar=THANKSGIVING_WEEK)), bot_state()
    times = [ny(text).to_pydatetime() for text in ("2026-11-25 08:00", "2026-11-25 16:15", "2026-11-26 16:15",
                                                   "2026-11-27 13:14", "2026-11-27 13:15")]

    for now in times:
        tick(state, run, now)

    assert audit_times(audit) == [times[0], times[1], times[4]]

def test_audit_is_skipped_while_settling_fails_and_runs_once_it_works(bot_conn):
    """Skip the audit when stuck orders can't be settled (a missed fill would be recorded as manual), alert once, and
    run it on the next tick that settles"""
    audit, notes, failures = audit_recorder(), Notes(), [RuntimeError("boom")]

    def settle(conn, broker, now):
        if failures:
            raise failures.pop()
        return []

    run, state = services(bot_conn, audit=audit, notes=notes, settle=settle), bot_state()

    tick(state, run, at("08:00"))
    skipped = len(audit.calls)
    tick(state, run, at("08:01"))

    assert (skipped, audit_times(audit)) == (0, [at("08:01")])
    assert [m for m in criticals(notes) if "audit" in m][0].startswith(
        "The end-of-day audit job failed: RuntimeError: boom.")

def test_audit_is_skipped_when_the_fill_catch_up_fails(bot_conn):
    """Skip the audit and alert once when missed fills can't be caught up first, and audit on the next tick that
    catches up"""
    audit, notes, failures = audit_recorder(), Notes(), [DOWN]

    def catch_up(conn, broker, now):
        if failures:
            raise failures.pop()

    run, state = services(bot_conn, audit=audit, notes=notes, catch_up=catch_up), bot_state()

    tick(state, run, at("08:00"))
    skipped = len(audit.calls)
    tick(state, run, at("08:01"))

    assert (skipped, audit_times(audit)) == (0, [at("08:01")])
    assert sum(message.startswith("The end-of-day audit job failed") for message in criticals(notes)) == 1

def test_audit_passes_on_the_fill_catch_ups_alerts(bot_conn):
    """Send the alerts the fill catch-up returns, as the startup step does"""
    notes = Notes()

    def catch_up(conn, broker, now):
        return type("Result", (), {"alerts": [("critical", "missed fill", None), ("trades", "manual buy", "day")]})()

    tick(bot_state(), services(bot_conn, notes=notes, catch_up=catch_up), at("08:00"))

    assert "missed fill" in criticals(notes) and ("trades", "manual buy") in notes.sent

def test_audit_runs_after_the_cycle_and_reminders_after_the_audit(bot_conn):
    """Run the cycle (exits) first on an open tick, then the audit, then the reminders"""
    order = []
    run = services(bot_conn, cycle=lambda inputs, state: order.append("cycle"), audit=audit_recorder(order),
                   reminders=reminder_recorder(order), settle=lambda conn, broker, now: [],
                   catch_up=lambda conn, broker, now: None)

    tick(bot_state(), run, at("10:00"))

    assert order == ["cycle", "audit", "reminders"]

def test_audit_gets_the_calendar_routing_and_one_watch_shared_with_the_reminders(bot_conn):
    """Pass the calendar, a critical alert, notifications.send for the audit channel, and the same AuditWatch to
    every audit and reminder call"""
    audit, reminders, notes = audit_recorder(), reminder_recorder(), Notes()
    run, state = services(bot_conn, audit=audit, reminders=reminders, notes=notes), bot_state()

    for text in ("10:00", "10:01", "16:15"):
        tick(state, run, at(text))

    first, second = audit.calls
    watches = {id(call["watch"]) for call in audit.calls + reminders.calls}
    assert first["calendar"] is state.calendar and len(watches) == 1
    first["alert"]("audit broke")
    first["notify"]("audit", "audit line")
    assert notes.sent[-2:] == [("critical", "audit broke"), ("audit", "audit line")]

def test_audit_runs_once_through_an_evening_past_utc_midnight(bot_conn):
    """Keep the evening's ticks (past midnight UTC, still the same New York day) from auditing again"""
    audit = audit_recorder()
    run, state = services(bot_conn, audit=audit), bot_state()
    times = [at("16:15"), at("19:30"), at("20:30"), at("23:59")]

    for now in times:
        tick(state, run, now)

    assert audit_times(audit) == [at("16:15")]

def test_reminders_run_only_on_open_ticks(bot_conn):
    """Check the reminders on every tick while the market is open, and not before the open or after the close"""
    reminders = reminder_recorder()
    run, state = services(bot_conn, reminders=reminders), bot_state()

    for text in ("08:00", "09:30", "12:00", "16:00", "16:30"):
        tick(state, run, at(text))

    assert [call["now"] for call in reminders.calls] == [at("09:30"), at("12:00")]

ALPACA_DOWN = [AuditReport(WEDNESDAY, "not_run", cause="alpaca")]

def test_audit_alpaca_didnt_answer_is_retried_after_the_retry_minutes(bot_conn):
    """Try the audit again AUDIT_RETRY_MINUTES (15) after a batch Alpaca didn't answer, not every tick, and stop once
    a batch runs clean"""
    audit = audit_recorder(results=[ALPACA_DOWN])
    run, state = services(bot_conn, audit=audit), bot_state()

    for text in ("16:15", "16:16", "16:29", "16:30", "16:45"):
        tick(state, run, at(text))

    assert audit_times(audit) == [at("16:15"), at("16:30")]

def test_failed_audit_is_retried_after_new_york_midnight(bot_conn):
    """Keep retrying a failed audit into the next New York day, when today's audit time hasn't come yet"""
    audit = audit_recorder(results=[ALPACA_DOWN])
    run, state = services(bot_conn, audit=audit), bot_state()
    times = [at("23:50"), ny("2026-11-26 00:05").to_pydatetime()]

    for now in times:
        tick(state, run, now)

    assert audit_times(audit) == times

def test_audit_whose_settle_fails_at_the_audit_time_runs_after_midnight(bot_conn):
    """Run the day's audit on the first tick past midnight when settling failed at the audit time and every tick
    after it, though the next New York day (Thanksgiving) has no audit time"""
    audit, calls = audit_recorder(), []

    def settle(conn, broker, now):
        calls.append(now)
        if len(calls) in (2, 3):
            raise RuntimeError("boom")
        return []

    run, state = services(bot_conn, audit=audit, settle=settle), bot_state()
    late = ny("2026-11-26 00:00").to_pydatetime()

    for now in (at("08:00"), at("16:15"), at("23:59"), late):
        tick(state, run, now)

    assert audit_times(audit) == [at("08:00"), late]

def test_audit_waits_while_an_order_is_still_stuck_after_settling(bot_conn):
    """Skip the audit and alert once while settling leaves a stuck order (Alpaca didn't answer for it): its fill
    would be recorded as manual; audit, and say so once, on the first tick that has none"""
    audit, notes, stuck = audit_recorder(), Notes(), [["momentum-AAPL-buy-1"]] * 3

    def unsettled(conn, now, **kwargs):
        return stuck.pop() if stuck else []

    run, state = services(bot_conn, audit=audit, notes=notes, unsettled=unsettled), bot_state()

    for text in ("08:00", "08:01", "08:02", "08:03"):
        tick(state, run, at(text))

    assert audit_times(audit) == [at("08:03")]
    assert sum("momentum-AAPL-buy-1" in message for message in criticals(notes)) == 1
    assert criticals(notes).count("The end-of-day audit job runs again.") == 1

def test_restart_just_before_the_close_audits_after_it(bot_conn):
    """Wait with the startup audit in the last AUDIT_QUIET_MINUTES_BEFORE_CLOSE (30) of the session, so a long
    catch-up can't push the end-of-day close late, and after the close until the audit time"""
    audit = audit_recorder()
    run, state = services(bot_conn, audit=audit), bot_state()

    for text in ("15:30", "15:59", "16:00", "16:14", "16:15"):
        tick(state, run, at(text))

    assert audit_times(audit) == [at("16:15")]

def test_quiet_time_follows_a_half_days_close(bot_conn):
    """Start the quiet time 30 minutes before a 13:00 close on a half day"""
    audit = audit_recorder()
    run, state = services(bot_conn, audit=audit, calendar=CalendarSource(calendar=THANKSGIVING_WEEK)), bot_state()
    times = [ny(text).to_pydatetime() for text in ("2026-11-27 12:31", "2026-11-27 13:00", "2026-11-27 13:15")]

    for now in times:
        tick(state, run, now)

    assert audit_times(audit) == [times[2]]

def test_audit_the_database_couldnt_finish_is_retried(bot_conn):
    """Try again AUDIT_RETRY_MINUTES after a batch the database couldn't finish, like an Alpaca outage"""
    audit = audit_recorder(results=[[AuditReport(WEDNESDAY, "failed", cause="database")]])
    run, state = services(bot_conn, audit=audit), bot_state()

    for text in ("16:15", "16:29", "16:30"):
        tick(state, run, at(text))

    assert audit_times(audit) == [at("16:15"), at("16:30")]

@pytest.mark.parametrize("report", [AuditReport(WEDNESDAY, "failed", cause="data"),
                                    AuditReport(WEDNESDAY, "failed", cause="unexpected"),
                                    AuditReport(WEDNESDAY, "fail", 1)])
def test_audit_that_wont_fix_itself_waits_for_the_next_audit_time(bot_conn, report):
    """Don't retry a day that failed on its data or a bug, or a run that found problems: the next scheduled audit
    tries again"""
    audit = audit_recorder(results=[[report]])
    run, state = services(bot_conn, audit=audit), bot_state()

    for text in ("16:15", "16:30", "16:45"):
        tick(state, run, at(text))

    assert audit_times(audit) == [at("16:15")]

def test_retry_that_falls_in_the_quiet_time_waits_for_the_audit_time(bot_conn):
    """Hold a retry that comes due in the last 30 minutes of the session, and after the close, until the audit time"""
    audit = audit_recorder(results=[ALPACA_DOWN])
    run, state = services(bot_conn, audit=audit), bot_state()

    for text in ("15:20", "15:35", "16:00", "16:15"):
        tick(state, run, at(text))

    assert audit_times(audit) == [at("15:20"), at("16:15")]

def test_startup_after_the_close_waits_for_the_audit_time(bot_conn):
    """Start the first audit at the audit time, not at a restart between the close and it, so late fills are in"""
    audit = audit_recorder()
    run, state = services(bot_conn, audit=audit), bot_state()

    for text in ("16:05", "16:15"):
        tick(state, run, at(text))

    assert audit_times(audit) == [at("16:15")]

def test_audit_waits_for_an_order_placed_moments_ago_that_isnt_settled(bot_conn):
    """Count an order left unknown seconds ago as stuck too, so the audit doesn't record its fill as manual"""
    audit = audit_recorder()
    bot_conn.execute("INSERT INTO orders (client_order_id, side, requested_quantity, order_type, time_in_force, "
                     "submitted_at, [status], strategy_id, ticker_id) VALUES ('momentum-AAPL-buy-9', 'buy', 10, "
                     "'market', 'day', ?, 'unknown', ?, ?)",
                     (to_db_time(at("16:14:50")), add_strategy(bot_conn, "fresh"), ticker_id(bot_conn)))

    tick(bot_state(), services(bot_conn, audit=audit, unsettled=unsettled_orders), at("16:15"))

    assert audit.calls == []
