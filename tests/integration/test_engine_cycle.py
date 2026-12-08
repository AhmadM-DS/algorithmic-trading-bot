"""
test_engine_cycle.py
Integration tests for run_cycle's skeleton: one connection, which strategies run and when their candle
is remembered, and what happens when the connection, the risk snapshot or one step fails
"""

#Standard Library
from datetime import datetime

#Third Party Libraries
import pyodbc
import requests

#Local Imports
from config.constants import MARKET_DATA_PROFILES
from cycle_samples import (CloseFails, CycleConnection, Flaky, Notes, Swinger, at, criticals, held_by_seller, inputs,
                           priced, saved_signals, seen_before, skip_codes)
from engine import CycleState, run_cycle
from engine_samples import Buyer, FakeDataClient, Faulty, HalfHourBuyer, Recorder, Seller, TradingBroker, ny
from exit_samples import bracket_position
from risk_samples import FakeBroker, add_strategy, as_admin, open_position

FACTS_SQL = "SELECT o.strategy_id, t.ticker, o.side FROM orders"
"""The first statement building the order facts runs"""

FACTS_DENIED = pyodbc.ProgrammingError("42000", "The SELECT permission was denied on the object 'orders'")
"""Reading the order facts refused (not a lost connection)"""

class RecordingSeller(Seller):
    """Test-only strategy: Seller that records the tickers it ran on"""

    def __init__(self):
        self.seen = []

    def generate_signal(self, ticker, candles, position):
        self.seen.append(ticker)
        return super().generate_signal(ticker, candles, position)

class HeldBuyer(Buyer):
    """Test-only strategy: Buyer under the name "seller" (an off strategy that signals a buy on its held ticker)"""
    NAME = "seller"

def failing_facts() -> CycleState:
    """A cycle state that ran every test strategy on the 10:00 candle and whose order facts are already failing"""
    state = seen_before()
    state.step_watch.failing.add("order_facts")
    return state

def test_due_strategy_runs_and_the_cycle_reports_and_cleans_up(bot_conn):
    """Run a due shadow strategy, count its ticker, remember its candle, close the connection and resend once"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    recorder, conn, retries, state = Recorder(), CycleConnection(bot_conn), [], seen_before()

    report = run_cycle(inputs(conn, {"recorder": recorder}, retries=retries), state)

    assert (list(recorder.seen), report.tickers_checked, report.errors) == (["AAPL"], 1, 0)
    assert (state.last_candle["recorder"], conn.closed, retries) == (ny("2026-11-25 10:15"), 1, [1])

def test_same_candle_is_not_run_again_on_the_next_tick(bot_conn):
    """Skip a strategy on the next tick while its newest candle is the one it already ran on"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    recorder, conn, state = Recorder(), CycleConnection(bot_conn), seen_before()
    run_cycle(inputs(conn, {"recorder": recorder}), state)
    recorder.seen.clear()

    run_cycle(inputs(conn, {"recorder": recorder}, now=ny("2026-11-25 10:15:50").to_pydatetime()), state)

    assert recorder.seen == {}

def test_strategy_switched_off_or_not_loaded_does_not_run(bot_conn):
    """Run nothing for a strategy set to off in the table, or for a table row with no loaded strategy"""
    add_strategy(bot_conn, name="recorder", mode="off")
    add_strategy(bot_conn, name="ghost", mode="shadow")
    recorder = Recorder()

    report = run_cycle(inputs(CycleConnection(bot_conn), {"recorder": recorder}), seen_before())

    assert (recorder.seen, report.tickers_checked) == ({}, 0)

def test_risk_snapshot_outage_alerts_once_and_the_rest_of_the_cycle_runs(bot_conn):
    """Alert once when the snapshot can't be built, count it once, still reconcile-as-failed and run strategies,
    alert recovery once"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    recorder, conn, notes, state = Recorder(), CycleConnection(bot_conn), Notes(), seen_before()
    down = FakeBroker(error=True)

    first = run_cycle(inputs(conn, {"recorder": recorder}, broker=down, notes=notes), state)
    ran_while_down = list(recorder.seen)
    run_cycle(inputs(conn, {"recorder": recorder}, broker=down, notes=notes, now=ny("2026-11-25 10:15:50")), state)
    failed_while_down = state.reconciliation_watch.failed_checks
    run_cycle(inputs(conn, {"recorder": recorder}, notes=notes, now=ny("2026-11-25 10:16:10")), state)

    assert (ran_while_down, first.errors) == (["AAPL"], 1)
    assert (failed_while_down, state.reconciliation_watch.failed_checks) == (2, 0)
    assert notes.sent == [
        ("critical", "Risk snapshot unavailable: Couldn't build the risk snapshot: No answer from Alpaca: read timed "
                     "out. Buys are blocked; exits and sells still run."),
        ("critical", "Risk snapshot is back; buys can go out again."),
    ]

def test_database_unreachable_at_the_start_alerts_once_and_still_resends(bot_conn):
    """Alert once while the database can't be reached, report the error, still resend; alert once when it's back"""
    notes, retries, state = Notes(), [], seen_before()

    def unreachable():
        raise pyodbc.OperationalError("08001", "Login timeout expired")

    first = run_cycle(inputs(None, {}, notes=notes, retries=retries, connect=unreachable), state)
    run_cycle(inputs(None, {}, notes=notes, retries=retries, connect=unreachable), state)
    run_cycle(inputs(CycleConnection(bot_conn), {}, notes=notes, retries=retries), state)

    assert (first.errors, first.tickers_checked, retries) == (1, 0, [1, 1, 1])
    assert notes.sent == [
        ("critical", "Couldn't reach the database: ('08001', 'Login timeout expired'). Nothing runs this cycle, "
                     "exits included; the next tick retries."),
        ("critical", "Database connection is back."),
    ]

def test_connection_lost_mid_cycle_ends_the_cycle_closes_it_and_alerts_once(bot_conn):
    """End the cycle when the connection drops partway, still close it and resend, and alert the outage once"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    lost = pyodbc.OperationalError("08S01", "Communication link failure")
    conn = CycleConnection(bot_conn, "SELECT strategy_id, strategy, time_frame", lost)
    recorder, notes, retries, state = Recorder(), Notes(), [], seen_before()

    first = run_cycle(inputs(conn, {"recorder": recorder}, notes=notes, retries=retries), state)
    run_cycle(inputs(conn, {"recorder": recorder}, notes=notes, retries=retries), state)

    assert (first.errors, recorder.seen, conn.closed, retries) == (1, {}, 2, [1, 1])
    assert notes.sent == [("critical", "Lost the database connection mid-cycle: ('08S01', 'Communication link "
                                       "failure'). The cycle ended; the next tick retries.")]

def test_bug_in_one_step_alerts_once_and_the_exits_still_run(bot_conn, monkeypatch):
    """Keep running the cycle's later steps (exits above all) when reconcile hits a bug, alerting it once"""
    exits = []

    def broken_reconcile(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle.reconcile", broken_reconcile)
    monkeypatch.setattr("engine.cycle.run_exits", lambda *args, **kwargs: exits.append(1))
    conn, notes, state = CycleConnection(bot_conn), Notes(), seen_before()

    first = run_cycle(inputs(conn, {}, notes=notes), state)
    run_cycle(inputs(conn, {}, notes=notes), state)

    assert (first.errors, exits) == (1, [1, 1])
    assert notes.sent == [("critical", "Cycle step reconcile failed: RuntimeError: boom. The other steps still run.")]

def test_nothing_is_reviewed_or_saved_without_a_risk_snapshot(bot_conn):
    """Save no signal while the snapshot is down: buys can't be decided (sells take the D10 path in the order step)"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    notes = Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"),
                     broker=FakeBroker(error=True), notes=notes), seen_before())

    alerts = [message[:26] for _, message in notes.sent]
    assert (saved_signals(bot_conn), alerts) == ([], ["Risk snapshot unavailable:"])

def test_bug_reviewing_one_signal_alerts_once_and_the_others_are_saved(bot_conn):
    """Keep saving the other signals when reviewing one raises, and alert that one once"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    add_strategy(bot_conn, name="swinger", mode="shadow")
    notes = Notes()

    report = run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer(), "swinger": Swinger()},
                              data_client=priced("AAPL"), notes=notes), seen_before())

    assert ([row[0] for row in saved_signals(bot_conn)], report.errors) == (["buyer"], 1)
    assert notes.sent == [("critical", "Couldn't review swinger buy AAPL: ValueError: No order checks for holding "
                                       "type 'swing'. Expected one of ['day']. The other signals still go through; "
                                       "this one waits for the strategy's next signal.")]

def test_order_facts_unavailable_reviews_nothing_and_alerts_once(bot_conn):
    """Review and save no buy when the open orders can't be read for the facts, and alert it once"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    denied = pyodbc.ProgrammingError("42000", "The SELECT permission was denied on the object 'orders'")
    conn = CycleConnection(bot_conn, "SELECT o.strategy_id, t.ticker, o.side FROM orders", denied)
    notes = Notes()

    run_cycle(inputs(conn, {"buyer": Buyer()}, data_client=priced("AAPL"), notes=notes), seen_before())

    assert (saved_signals(bot_conn), [message[:38] for _, message in notes.sent]) == \
        ([], ["Order facts unavailable: Couldn't read"])

def test_strategy_is_told_every_share_it_holds_across_positions(bot_conn):
    """Add up a strategy's positions in one ticker: two positions of 5 and 3 shares are 8 held"""
    recorder_id = add_strategy(bot_conn, name="recorder", mode="shadow")
    open_position(bot_conn, recorder_id, shares=5, number=1)
    open_position(bot_conn, recorder_id, shares=3, number=2)
    recorder = Recorder()

    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": recorder}, broker=FakeBroker(positions={"AAPL": 8})),
              seen_before())

    assert recorder.seen["AAPL"][1] == 8

def test_failed_risk_event_record_keeps_the_snapshot(bot_conn):
    """Keep a good snapshot when saving its events fails: one step alert, no snapshot-unavailable alert"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    denied = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'bot_events'")
    notes = Notes()

    run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO bot_events", denied), {"recorder": Recorder()},
                     broker=FakeBroker(equity="940", last_equity="1000"), notes=notes), seen_before())

    assert [message[:38] for _, message in notes.sent] == ["Cycle step risk_events failed: Program"]

def test_failed_step_asks_for_a_rollback(bot_conn, monkeypatch):
    """Roll back what a failed step left open, so the next step's commit can't save half of it"""
    def broken_reconcile(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle.reconcile", broken_reconcile)
    conn = CycleConnection(bot_conn)

    run_cycle(inputs(conn, {}), seen_before())

    assert conn.rollbacks == 1

def test_candle_is_run_again_when_its_signals_could_not_be_handled(bot_conn, monkeypatch):
    """Leave last_candle where it was when the review step fails, so the next tick runs the same candle again"""
    import engine.cycle
    real, calls = engine.cycle.review_candidates, []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr("engine.cycle.review_candidates", fails_once)
    add_strategy(bot_conn, name="buyer", mode="shadow")
    state = seen_before()
    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL")), state)

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"),
                     now=ny("2026-11-25 10:15:50").to_pydatetime()), state)

    assert [row[0] for row in saved_signals(bot_conn)] == ["buyer"]

def test_after_a_restart_the_current_candle_is_skipped_and_the_next_one_runs(bot_conn):
    """Run nothing on the candle that was current at a restart (a tick before it may have handled it), then run
    on the next candle"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    recorder, state = Recorder(), CycleState()
    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": recorder}), state)
    ran_at_restart = dict(recorder.seen)

    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": recorder}, now=ny("2026-11-25 10:30:30").to_pydatetime()),
              state)

    assert (ran_at_restart, list(recorder.seen)) == ({}, ["AAPL"])

def test_signal_failure_that_stops_recurring_alerts_again_next_time(bot_conn):
    """Close a signal's failure once its strategy runs without that signal, so the next failure alerts again"""
    add_strategy(bot_conn, name="swinger", mode="shadow")
    flaky, notes, state = Flaky(), Notes(), seen_before()

    for minute, quiet in (("10:15:30", False), ("10:30:30", True), ("10:45:30", False)):
        flaky.quiet = quiet
        run_cycle(inputs(CycleConnection(bot_conn), {"swinger": flaky}, data_client=priced("AAPL"), notes=notes,
                         now=ny(f"2026-11-25 {minute}").to_pydatetime()), state)

    assert [message[:31] for _, message in notes.sent] == ["Couldn't review swinger buy AAP"] * 2

def test_bug_handling_the_signals_is_a_failed_step_and_the_cycle_still_finishes(bot_conn, monkeypatch):
    """Catch a bug outside review itself (building the signals' stamp) as a step: alerted once, counted, the cycle
    still resends and reports"""
    def broken_stamp(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle.SignalStamp", broken_stamp)
    add_strategy(bot_conn, name="buyer", mode="shadow")
    notes, retries = Notes(), []

    report = run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), notes=notes,
                              retries=retries), seen_before())

    assert (report.errors, retries) == (1, [1])
    assert notes.sent == [("critical", "Cycle step signals failed: RuntimeError: boom. The other steps still run.")]

def test_bug_building_the_snapshot_is_counted_once(bot_conn, monkeypatch):
    """Count a bug in the snapshot step as one error, not one for the bug and one more for the missing snapshot"""
    def broken_build(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle.build_context", broken_build)

    report = run_cycle(inputs(CycleConnection(bot_conn), {}), seen_before())

    assert report.errors == 1

def test_delayed_plan_runs_a_candle_only_once_the_lag_has_passed(bot_conn):
    """On the delayed plan (data 15 minutes behind), skip the 10:15 candle at 10:15:30 and run it at 10:30:30"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    recorder, state, delayed = Recorder(), seen_before(), MARKET_DATA_PROFILES["delayed"]
    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": recorder}, profile=delayed), state)
    ran_early = dict(recorder.seen)

    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": recorder}, profile=delayed,
                     now=ny("2026-11-25 10:30:30").to_pydatetime()), state)

    assert (ran_early, list(recorder.seen), state.last_candle["recorder"]) == ({}, ["AAPL"], ny("2026-11-25 10:15"))

def test_connection_lost_reading_the_order_facts_ends_the_cycle(bot_conn):
    """End the cycle on a lost connection while reading the facts, with the connection alert only"""
    sample = held_by_seller(bot_conn)
    lost = pyodbc.OperationalError("08S01", "Communication link failure")
    conn = CycleConnection(bot_conn, "SELECT o.strategy_id, t.ticker, o.side FROM orders", lost)
    broker, notes = TradingBroker(sample["orders"], positions={"AAPL": 10}), Notes()

    run_cycle(inputs(conn, {"seller": Seller()}, data_client=priced("AAPL"), broker=broker, notes=notes),
              seen_before())

    alerts = [message[:38] for _, message in notes.sent]
    assert (alerts, broker.sells()) == (["Lost the database connection mid-cycle"], [])

def test_bug_opening_the_connection_alerts_once_and_still_resends(bot_conn):
    """Treat a bug opening the connection like an unreachable database: counted, alerted once, still resent"""
    notes, retries, state = Notes(), [], seen_before()

    def broken():
        raise RuntimeError("boom")

    first = run_cycle(inputs(None, {}, notes=notes, retries=retries, connect=broken), state)
    run_cycle(inputs(None, {}, notes=notes, retries=retries, connect=broken), state)

    assert (first.errors, retries) == (1, [1, 1])
    assert notes.sent == [("critical", "Couldn't open the database connection: RuntimeError: boom. Nothing runs this "
                                       "cycle, exits included; the next tick retries.")]

def test_failed_price_state_record_alerts_once(bot_conn):
    """Alert once while saving the latest-price outage keeps failing, not every cycle"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    denied = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'bot_events'")
    data_client = FakeDataClient("AAPL", price_error=requests.exceptions.ConnectionError("down"))
    notes, state = Notes(), seen_before()

    for time in ("10:15:30", "10:30:30"):
        run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO bot_events", denied), {"buyer": Buyer()},
                         data_client=data_client, notes=notes, now=at(time)), state)

    recorded = [(kind, message.endswith("It's checked again at the next buy signal.")) for kind, message in notes.sent
                if message.startswith("Couldn't record the latest-price")]
    assert recorded == [("health", True)]

def test_errors_of_signals_before_a_failed_signals_step_are_counted(bot_conn, monkeypatch):
    """Count a sell that failed before the signals step itself failed: two errors, not one"""
    def broken_close(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.orders.close_position", broken_close)
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="shadow")
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    report = run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller(), "buyer": Buyer()},
                              data_client=priced("AAPL"), broker=broker, buy_order="bogus"), seen_before())

    assert report.errors == 2

def test_handled_candle_is_remembered_without_working_it_out_again(bot_conn, monkeypatch):
    """Remember the candle found when the strategy was due, so a later failure can't make it run twice"""
    import engine.cycle
    real, calls = engine.cycle.latest_close, []

    def second_call_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr("engine.cycle.latest_close", second_call_fails)
    add_strategy(bot_conn, name="recorder", mode="shadow")
    state = seen_before()

    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": Recorder()}), state)

    assert state.last_candle["recorder"] == ny("2026-11-25 10:15")

def test_failure_of_a_strategy_switched_off_alerts_again_when_it_comes_back(bot_conn):
    """Close a strategy's failures silently once it's no longer active, so they alert again if it returns failing"""
    add_strategy(bot_conn, name="faulty", mode="shadow")
    notes, state = Notes(), seen_before()

    for time, mode in (("10:15:30", "shadow"), ("10:30:30", "off"), ("10:45:30", "shadow")):
        as_admin(bot_conn, "UPDATE strategies SET mode = ? WHERE strategy = 'faulty'", (mode,))
        run_cycle(inputs(CycleConnection(bot_conn), {"faulty": Faulty()}, data_client=priced("AAPL", "MSFT"),
                         notes=notes, watchlist=("AAPL", "MSFT"), now=at(time)), state)

    failed = [kind for kind, message in notes.sent if message.startswith("faulty failed on 1 ticker: MSFT")]
    assert failed == ["health", "health"]

FOUR_TICKS = (("10:15:30", "shadow"), ("10:30:30", "shadow"), ("10:45:30", "off"), ("11:00:30", "shadow"))
"""Failing twice while active (one alert), switched off, then back and failing (alerts again)"""

def test_time_frame_failure_is_kept_while_active_and_closed_when_no_strategy_uses_it(bot_conn):
    """Alert a 30Min fetch failure once while its strategy runs, close it silently once no active strategy uses
    30Min, and alert again when it comes back failing"""
    add_strategy(bot_conn, name="half_hour", mode="shadow")
    notes, state = Notes(), CycleState(last_candle={"half_hour": ny("2026-11-25 09:30")})
    down = FakeDataClient("AAPL", error=requests.exceptions.ConnectionError("down"), fail={"30Min"})

    for time, mode in FOUR_TICKS:
        as_admin(bot_conn, "UPDATE strategies SET mode = ? WHERE strategy = 'half_hour'", (mode,))
        run_cycle(inputs(CycleConnection(bot_conn), {"half_hour": HalfHourBuyer()}, data_client=down, notes=notes,
                         now=at(time)), state)

    fetches = [kind for kind, message in notes.sent if message.startswith("Couldn't fetch 30Min candles")]
    assert fetches == ["health", "health"]

def test_signal_failure_is_kept_while_active_and_closed_when_its_strategy_is_switched_off(bot_conn):
    """Alert a signal's review failure once while its strategy runs, close it silently once the strategy is
    switched off, and alert again when it comes back failing"""
    add_strategy(bot_conn, name="swinger", mode="shadow")
    notes, state = Notes(), seen_before()

    for time, mode in FOUR_TICKS:
        as_admin(bot_conn, "UPDATE strategies SET mode = ? WHERE strategy = 'swinger'", (mode,))
        run_cycle(inputs(CycleConnection(bot_conn), {"swinger": Flaky()}, data_client=priced("AAPL"), notes=notes,
                         now=at(time)), state)

    reviews = [kind for kind, message in notes.sent if message.startswith("Couldn't review swinger buy AAPL")]
    assert reviews == ["critical", "critical"]

def test_order_facts_outage_alerts_once_and_recovers_once(bot_conn):
    """Alert once over two ticks without order facts, and once when they're back"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    denied = pyodbc.ProgrammingError("42000", "The SELECT permission was denied on the object 'orders'")
    facts_sql = "SELECT o.strategy_id, t.ticker, o.side FROM orders"
    notes, state = Notes(), seen_before()
    ticks = (("10:15:30", CycleConnection(bot_conn, facts_sql, denied)),
             ("10:30:30", CycleConnection(bot_conn, facts_sql, denied)),
             ("10:45:30", CycleConnection(bot_conn)))

    for time, conn in ticks:
        run_cycle(inputs(conn, {"buyer": Buyer()}, data_client=priced("AAPL"), notes=notes, now=at(time)), state)

    facts = [(kind, message[:28]) for kind, message in notes.sent if message.startswith("Order facts")]
    assert facts == [("health", "Order facts unavailable: Cou"), ("health", "Order facts are back; buys a")]

def test_failing_data_check_is_remembered_between_ticks(bot_conn, monkeypatch):
    """Alert a failing data check once over two ticks"""
    def broken(*args, **kwargs):
        raise TypeError("bad timestamp")

    monkeypatch.setattr("engine.strategies.check_candles", broken)
    add_strategy(bot_conn, name="recorder", mode="shadow")
    state, notes = seen_before(), Notes()

    for _ in range(2):
        state.last_candle["recorder"] = ny("2026-11-25 10:00")
        run_cycle(inputs(CycleConnection(bot_conn), {"recorder": Recorder()}, notes=notes), state)

    assert [kind for kind, message in notes.sent if message.startswith("15Min data checks failed")] == ["health"]

def test_unused_time_frames_data_check_failures_are_closed_silently(bot_conn):
    """Forget a failing data check of a time frame no strategy uses any more, with no alert"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    state, notes = seen_before(), Notes()
    state.check_watch.update("30Min", {"AAPL"}, {"AAPL": "TypeError: bad timestamp"})

    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": Recorder()}, notes=notes), state)

    assert (state.check_watch.failing, notes.sent) == (set(), [])

def test_bug_forgetting_retired_failures_still_runs_the_exits(bot_conn, monkeypatch):
    """Treat a bug in the cycle's own bookkeeping as a failed step: alerted once, and the exits still run"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle._forget_retired", broken)
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, opened_at=datetime(2026, 11, 24, 15, 0))
    broker, notes = TradingBroker(leftover["orders"], positions={"AAPL": 10}), Notes()

    report = run_cycle(inputs(CycleConnection(bot_conn), {}, broker=broker, notes=notes), seen_before())

    assert (broker.sells(), report.errors) == ([("AAPL", 10)], 1)
    assert notes.sent == [("critical", "Cycle step forget_retired failed: RuntimeError: boom. The other steps still "
                                       "run.")]

def test_connection_that_cannot_be_closed_still_reports_without_an_alert(bot_conn):
    """Log a connection that can't be closed and still return the report, with no alert"""
    notes = Notes()

    report = run_cycle(inputs(CloseFails(bot_conn), {}, notes=notes), seen_before())

    assert (report.errors, notes.sent) == (0, [])

def test_strategy_failing_on_a_ticker_it_holds_alerts_critical(bot_conn):
    """Send a strategy's failure on a ticker it holds to critical: its sell signal stops (6.5b D3)"""
    faulty_id = add_strategy(bot_conn, name="faulty", mode="shadow")
    open_position(bot_conn, faulty_id, ticker="MSFT")
    notes = Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {"faulty": Faulty()}, data_client=priced("AAPL", "MSFT"),
                     broker=FakeBroker(positions={"MSFT": 5}), notes=notes, watchlist=("AAPL",)), seen_before())

    assert [kind for kind, message in notes.sent if message.startswith("faulty failed on 1 ticker: MSFT")] == \
        ["critical"]


def test_order_facts_recover_in_a_cycle_with_no_signal(bot_conn):
    """Check the order facts again in a cycle with no signal while they're failing, so the recovery doesn't wait for
    the next signal; a cycle where they still fail counts an error and alerts nothing more"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    notes, state = Notes(), seen_before()
    ticks = (("10:15:30", CycleConnection(bot_conn, FACTS_SQL, FACTS_DENIED)),
             ("10:16:30", CycleConnection(bot_conn, FACTS_SQL, FACTS_DENIED)),
             ("10:17:30", CycleConnection(bot_conn)))

    reports = [run_cycle(inputs(conn, {"buyer": Buyer()}, data_client=priced("AAPL"), notes=notes, now=at(time)),
                         state) for time, conn in ticks]

    facts = [kind for kind, message in notes.sent if message.startswith("Order facts")]
    assert facts == ["health", "health"]
    assert notes.sent[-1] == ("health", "Order facts can be read again.")
    assert [report.errors for report in reports] == [1, 1, 0]

def test_order_facts_not_failing_are_not_checked_without_a_signal(bot_conn):
    """Read nothing extra in a cycle with no signal while the order facts work"""
    conn = CycleConnection(bot_conn, FACTS_SQL, FACTS_DENIED)

    report = run_cycle(inputs(conn, {}, now=at("10:16:30")), seen_before())

    assert report.errors == 0

def test_off_strategy_holding_a_position_runs_on_its_held_tickers_only_and_sells(bot_conn):
    """Run an off strategy that still holds a position on its held tickers only (not the watchlist), so its sell
    signal still closes the position (STR-10, 6.5c D2)"""
    sample = held_by_seller(bot_conn, mode="off")
    seller = RecordingSeller()
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": seller}, data_client=priced("AAPL", "MSFT"), broker=broker,
                     watchlist=("MSFT",)), seen_before())

    assert (seller.seen, broker.sells()) == (["AAPL"], [("AAPL", 10)])


def test_order_facts_check_that_hits_a_bug_counts_an_error_and_alerts_nothing_more(bot_conn, monkeypatch):
    """Handle a bug in the order facts check like the review does (the facts stay failing, one error), not as a new
    failing step"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.review.build_order_facts", broken)
    notes = Notes()

    report = run_cycle(inputs(CycleConnection(bot_conn), {}, notes=notes, now=at("10:16:30")), failing_facts())

    assert (report.errors, notes.sent) == (1, [])

def test_order_facts_check_runs_after_a_failed_strategies_step(bot_conn, monkeypatch):
    """Check the failing order facts even when the strategies step failed, so their recovery still comes"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle.run_strategies", broken)
    add_strategy(bot_conn, name="buyer", mode="shadow")
    notes = Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, notes=notes), failing_facts())

    assert ("health", "Order facts can be read again.") in notes.sent

def test_off_strategy_with_a_held_ticker_buy_signal_saves_it_skipped_strategy_off(bot_conn):
    """Save an off strategy's buy signal on a ticker it holds skipped as strategy_off, with no order sent"""
    sample = held_by_seller(bot_conn, mode="off")
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": HeldBuyer()}, data_client=priced("AAPL"), broker=broker,
                     watchlist=()), seen_before())

    assert (skip_codes(bot_conn), broker.buys()) == ({"strategy_off"}, [])
