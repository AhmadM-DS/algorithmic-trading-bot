"""
test_exit_sweep.py
Integration tests for exits.run_exits: which positions and buys the sweep closes, when, and its alerts
"""

#Standard Library
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

#Third Party Libraries
import pandas as pd
import pyodbc
import pytest

#Local Imports
import exits.sweep
from execution.broker import BrokerOrder, OrderRejected
from exits import ExitWatch, ShareBook, close_position, run_exits
from exit_samples import (CALENDAR, MIDDAY, OPEN, CommitCounter, FakeExitBroker, add_strategy, alpaca_unavailable,
                          bracket_position, sell_rows, strategy_id, ticker_id)
from risk_samples import add_signal
from storage.fills import update_order_from_broker
from storage.orders import insert_order

CLOSE_START = datetime(2026, 11, 9, 20, 50)

@pytest.fixture
def conn(bot_conn):
    """The bot connection, with commits counted instead of made"""
    return CommitCounter(bot_conn)

@pytest.fixture
def alerts(capture_critical):
    """Capture Discord critical alerts instead of sending them"""
    return capture_critical("exits.close", "exits.sweep", "execution.orders")

def sweep(conn, broker, at, watch=None, calendar=CALENDAR, book=None):
    """Run one sweep at a naive UTC time with no real waiting, from book's count (a fresh one unless given)"""
    return run_exits(conn, broker, calendar, at.replace(tzinfo=timezone.utc), watch or ExitWatch(),
                     book or ShareBook(broker), sleep=[].append)

def three_holders(conn) -> tuple:
    """alpha and beta holding 10 AAPL each, gamma 10 MSFT, all day positions; returns (their samples, the broker)"""
    samples = (bracket_position(conn, add_strategy(conn, "alpha"), number=1),
               bracket_position(conn, add_strategy(conn, "beta"), number=2),
               bracket_position(conn, add_strategy(conn, "gamma"), ticker="MSFT", number=3))
    orders = [order for sample in samples for order in sample["orders"]]
    return samples, FakeExitBroker(orders, positions={"AAPL": 20, "MSFT": 10})

def failing_alpha(monkeypatch, first, errors):
    """Make alpha's close raise each error in turn (None: close it for real); the others close for real"""
    real, queue = exits.sweep.close_position, list(errors)

    def close(position, *args, **kwargs):
        if position["position_id"] == first["position"]["position_id"] and queue:
            error = queue.pop(0)
            if error is not None:
                raise error
        return real(position, *args, **kwargs)

    monkeypatch.setattr("exits.sweep.close_position", close)

DENIED = pyodbc.ProgrammingError("42000", "The SELECT permission was denied on the object 'orders'")
"""A close's database error that isn't a lost connection"""

FRIDAY_AFTERNOON = datetime(2026, 11, 6, 20, 0)
"""The trading day before CALENDAR's Monday"""

@pytest.fixture
def health(monkeypatch, alerts):
    """Capture the sweep's other alerts as (kind, message), its critical ones still in alerts"""
    sent = []

    def record(kind, message, asset=None):
        if kind == "critical":
            alerts.append(message)
        else:
            sent.append((kind, message))

    monkeypatch.setattr("exits.sweep.send", record)
    return sent

def test_closed_market_does_nothing(conn, alerts):
    """Leave everything alone outside regular hours"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    report = sweep(conn, broker, datetime(2026, 11, 9, 21, 5))

    assert report.status == "market_closed"
    assert broker.calls == []

def test_day_position_stays_open_before_the_close_time(conn, alerts):
    """Leave a day position alone at 15:49 New York"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    report = sweep(conn, broker, CLOSE_START - timedelta(minutes=1))

    assert report.results == ()
    assert broker.sells() == []

def test_day_position_closes_at_ten_minutes_before_the_close(conn, alerts):
    """Sell a day position at 15:50 New York with exit_reason end_of_day"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    report = sweep(conn, broker, CLOSE_START)

    assert [r.status for r in report.results] == ["sent"]
    (sell,) = sell_rows(conn, sample["position"]["position_id"])
    assert sell.exit_reason == "end_of_day"

def test_early_close_day_closes_ten_minutes_before_its_own_close(conn, alerts):
    """Sell at 12:50 New York on a half day that closes at 13:00"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    half_day = {date(2026, 11, 9): {"open": pd.Timestamp("2026-11-09 14:30", tz="UTC"),
                                    "close": pd.Timestamp("2026-11-09 18:00", tz="UTC")}}

    report = sweep(conn, broker, datetime(2026, 11, 9, 17, 50), calendar=half_day)

    assert broker.sells() == [("AAPL", 10)]

def test_swing_position_is_never_closed_at_the_end_of_the_day(conn, alerts):
    """Leave a swing position open through the end-of-day sweep"""
    sample = bracket_position(conn, add_strategy(conn, "swinger", "swing"), holding_type="swing")
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    sweep(conn, broker, CLOSE_START)

    assert broker.sells() == []

def test_day_position_closes_even_when_its_strategy_is_off(conn, alerts):
    """Close it anyway: off, halts and the kill switch only block buys"""
    momentum = add_strategy(conn)
    sample = bracket_position(conn, momentum)
    conn.execute("REVERT;")
    conn.execute("UPDATE strategies SET mode = 'off' WHERE strategy_id = ?", momentum)
    conn.execute("EXECUTE AS USER = 'test_bot';")
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})

    sweep(conn, broker, CLOSE_START)

    assert broker.sells() == [("AAPL", 10)]

def test_two_positions_in_one_ticker_share_alpacas_count(conn, alerts):
    """Read Alpaca's positions once and never sell more than it holds across both closes"""
    first = bracket_position(conn, add_strategy(conn, "alpha"), shares=50, number=1)
    second = bracket_position(conn, add_strategy(conn, "beta"), shares=50, number=2)
    broker = FakeExitBroker(first["orders"] + second["orders"], positions={"AAPL": 70})

    sweep(conn, broker, CLOSE_START)

    assert broker.sells() == [("AAPL", 50), ("AAPL", 20)]
    assert broker.calls.count(("positions",)) == 1

def test_leftover_from_an_earlier_day_closes_at_the_open_with_one_alert(conn, alerts):
    """Close a day position still open from Friday at Monday's first sweep, alerting once"""
    sample = bracket_position(conn, add_strategy(conn), opened_at=datetime(2026, 11, 6, 15, 0))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    watch = ExitWatch()

    sweep(conn, broker, OPEN + timedelta(minutes=1), watch)
    sweep(conn, broker, OPEN + timedelta(minutes=2), watch)

    assert broker.sells() == [("AAPL", 10)]
    assert len([a for a in alerts if "still open at today's open" in a]) == 1
    (sell,) = sell_rows(conn, sample["position"]["position_id"])
    assert sell.exit_reason == "end_of_day"

def test_waiting_day_buy_is_cancelled_at_the_close(conn, alerts):
    """Cancel a day buy that hasn't filled yet, so it can't open a position after the sweep"""
    momentum = add_strategy(conn)
    insert_order(conn, client_order_id="late-buy", alpaca_order_id="alpaca-late-buy", side="buy", quantity=5,
                 order_type="market", time_in_force="day", submitted_at=CLOSE_START - timedelta(minutes=5),
                 status="accepted", strategy_id=momentum, ticker_id=ticker_id(conn, "HALT"))
    broker = FakeExitBroker([BrokerOrder("alpaca-late-buy", "late-buy", "buy", "market", "day", "accepted", 5, 0,
                                         None, None, None)])

    report = sweep(conn, broker, CLOSE_START)

    assert report.cancelled_buys == ("late-buy",)

def test_manual_buy_is_not_cancelled_at_the_close(conn, alerts):
    """Leave a buy placed by hand in the Alpaca app alone"""
    insert_order(conn, client_order_id="my-buy", alpaca_order_id="alpaca-my-buy", side="buy", quantity=5,
                 order_type="market", time_in_force="day", submitted_at=CLOSE_START, status="accepted",
                 strategy_id=strategy_id(conn, "manual"), ticker_id=ticker_id(conn, "MINE"))
    broker = FakeExitBroker()

    report = sweep(conn, broker, CLOSE_START)

    assert report.cancelled_buys == ()

def test_rejected_signal_sell_is_retried_next_cycle_with_its_reason(conn, alerts):
    """Try a failed signal close again at the next sweep, mid-day, still as a signal sell"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10}, sell_error=OrderRejected("halted"))
    close_position(sample["position"], "signal", conn, broker, now=MIDDAY, sleep=[].append)
    broker.sell_error = None

    report = sweep(conn, broker, MIDDAY + timedelta(minutes=1), ExitWatch())

    assert [r.status for r in report.results] == ["sent"]
    assert [row.exit_reason for row in sell_rows(conn, sample["position"]["position_id"])] == ["signal", "signal"]

def test_stuck_close_alerts_once_after_three_minutes(conn, alerts):
    """Send one critical alert when the sell still can't go out three minutes after the close started"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions_error=alpaca_unavailable())
    watch = ExitWatch()

    for minute in range(6):
        sweep(conn, broker, CLOSE_START + timedelta(minutes=minute), watch)

    stuck = [a for a in alerts if "still open 3 minutes" in a]
    assert len(stuck) == 1

def test_no_alert_before_three_minutes(conn, alerts):
    """Stay quiet while a close has been failing for less than three minutes"""
    sample = bracket_position(conn, add_strategy(conn))
    broker = FakeExitBroker(sample["orders"], positions_error=alpaca_unavailable())
    watch = ExitWatch()

    for minute in range(3):
        sweep(conn, broker, CLOSE_START + timedelta(minutes=minute), watch)

    assert alerts == []

def test_watch_forgets_a_position_once_it_closes(conn, alerts):
    """Drop a closed position from the watch on the next sweep"""
    watch = ExitWatch()
    watch.start(999999, "signal", MIDDAY)

    sweep(conn, FakeExitBroker(), MIDDAY, watch)

    assert 999999 not in watch.closing

def test_bug_before_anything_was_sent_leaves_every_other_position_closing(conn, alerts, monkeypatch):
    """Keep closing every other position, the same ticker's included, when one close hits a bug before any sell
    was sent (rolled back, alerted once): its count is still right, so one bad position never holds the others"""
    import exits.sweep
    real = exits.sweep.close_position
    (first, _, _), broker = three_holders(conn)

    def alpha_raises(position, *args, **kwargs):
        if position["position_id"] == first["position"]["position_id"]:
            raise RuntimeError("boom")
        return real(position, *args, **kwargs)

    monkeypatch.setattr("exits.sweep.close_position", alpha_raises)
    watch = ExitWatch()

    report = sweep(conn, broker, CLOSE_START, watch)
    rollbacks = conn.rollbacks
    sweep(conn, broker, CLOSE_START + timedelta(minutes=1), watch)

    assert (broker.sells(), rollbacks) == ([("AAPL", 10), ("MSFT", 10)], 1)
    assert [result.status for result in report.results] == ["error", "sent", "sent"]
    assert len([alert for alert in alerts if "hit a bug" in alert]) == 1

def test_bug_after_a_sell_was_sent_spends_the_ticker_and_leaves_its_other_positions_alone(conn, alerts, monkeypatch):
    """Leave the rest of a ticker untouched this sweep (exit orders kept) once a close raised after its sell went
    out, since the count may be missing that sell; other tickers still close"""
    import exits.close
    real, calls = exits.close.place_order, []
    (_, second, _), broker = three_holders(conn)

    def sends_then_raises(*args, **kwargs):
        calls.append(1)
        result = real(*args, **kwargs)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return result

    monkeypatch.setattr("exits.close.place_order", sends_then_raises)
    watch, book = ExitWatch(), ShareBook(broker)

    report = sweep(conn, broker, CLOSE_START, watch, book=book)

    beta_legs = {order.alpaca_order_id for order in second["orders"]}
    cancelled = {call[1] for call in broker.calls if call[0] == "cancel"}
    assert (broker.sells(), book.unusable("AAPL")) == ([("AAPL", 10), ("MSFT", 10)], "spent")
    assert [result.status for result in report.results] == ["error", "spent", "sent"]
    assert (beta_legs & cancelled, second["position"]["position_id"] in watch.closing) == (set(), True)

def test_database_error_on_one_close_is_rolled_back_and_the_others_still_close(conn, alerts, monkeypatch):
    """Roll back a close that failed on the database (not a lost connection), record it, and close the rest"""
    import exits.sweep
    real = exits.sweep.close_position
    (first, _, _), broker = three_holders(conn)
    denied = pyodbc.ProgrammingError("42000", "The SELECT permission was denied on the object 'orders'")

    def alpha_denied(position, *args, **kwargs):
        if position["position_id"] == first["position"]["position_id"]:
            raise denied
        return real(position, *args, **kwargs)

    monkeypatch.setattr("exits.sweep.close_position", alpha_denied)

    report = sweep(conn, broker, CLOSE_START)

    assert [result.status for result in report.results] == ["database_down", "sent", "sent"]
    assert (broker.sells(), conn.rollbacks) == ([("AAPL", 10), ("MSFT", 10)], 1)

def test_lost_connection_stops_the_sweep(conn, alerts, monkeypatch):
    """Stop at a close whose connection was lost: nothing after it is tried this sweep, and the report says the
    connection was lost"""
    import exits.sweep
    real = exits.sweep.close_position
    (first, _, _), broker = three_holders(conn)

    def alpha_lost(position, *args, **kwargs):
        if position["position_id"] == first["position"]["position_id"]:
            raise pyodbc.OperationalError("08S01", "Communication link failure")
        return real(position, *args, **kwargs)

    monkeypatch.setattr("exits.sweep.close_position", alpha_lost)

    report = sweep(conn, broker, CLOSE_START)

    assert ([result.status for result in report.results], broker.sells()) == (["database_down"], [])
    assert report.lost_connection

def test_close_that_keeps_hitting_a_bug_alerts_once_and_once_when_it_works(conn, alerts, monkeypatch):
    """Alert a close's bug once while it keeps failing, and once when that position's close works again"""
    (first, _, _), broker = three_holders(conn)
    failing_alpha(monkeypatch, first, [RuntimeError("boom"), RuntimeError("boom"), None])
    watch, position_id = ExitWatch(), first["position"]["position_id"]

    for minute in range(3):
        sweep(conn, broker, CLOSE_START + timedelta(minutes=minute), watch)

    assert [alert for alert in alerts if f"position {position_id}" in alert.lower()] == [
        f"Closing position {position_id} (alpha AAPL, end_of_day) hit a bug: RuntimeError: boom. The other positions "
        "still close; the bot retries it every minute.",
        f"Closing position {position_id} (alpha AAPL, end_of_day) works again: sent."]

def test_close_that_fails_on_the_database_alerts_once_and_once_when_it_works(conn, alerts, monkeypatch):
    """Alert a close's database error (not a lost connection) once, and once when that position's close works"""
    (first, _, _), broker = three_holders(conn)
    failing_alpha(monkeypatch, first, [DENIED, DENIED, None])
    watch, position_id = ExitWatch(), first["position"]["position_id"]

    for minute in range(3):
        sweep(conn, broker, CLOSE_START + timedelta(minutes=minute), watch)

    assert [alert for alert in alerts if f"position {position_id}" in alert.lower()] == [
        f"Closing position {position_id} (alpha AAPL, end_of_day) failed on the database: {DENIED}. The other "
        "positions still close; the bot retries it every minute.",
        f"Closing position {position_id} (alpha AAPL, end_of_day) works again: sent."]

def test_close_that_keeps_failing_still_gets_the_stuck_alert(conn, alerts, monkeypatch):
    """Send the three-minute stuck alert for a close that keeps hitting a bug, as for any close that can't finish"""
    (first, _, _), broker = three_holders(conn)
    failing_alpha(monkeypatch, first, [RuntimeError("boom")] * 6)
    watch, alpha = ExitWatch(), f"Position {first['position']['position_id']} "

    for minute in range(6):
        sweep(conn, broker, CLOSE_START + timedelta(minutes=minute), watch)

    assert len([alert for alert in alerts if alert.startswith(alpha) and "still open 3 minutes" in alert]) == 1

def test_signal_handoff_from_an_earlier_session_that_sent_nothing_is_dropped_at_the_open(conn, alerts, health):
    """Forget a signal sell handed to the sweep on an earlier day that never sent anything (its stop and target are
    still live): one health alert, nothing sold, and the strategy signals again if it still wants out"""
    sample = bracket_position(conn, add_strategy(conn, "swinger", "swing"), holding_type="swing",
                              opened_at=datetime(2026, 11, 6, 15, 0))
    position_id = sample["position"]["position_id"]
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10})
    watch = ExitWatch()
    watch.start(position_id, "signal", FRIDAY_AFTERNOON, signal_id=7)

    first = sweep(conn, broker, OPEN + timedelta(minutes=1), watch)
    second = sweep(conn, broker, OPEN + timedelta(minutes=2), watch)

    assert (broker.sells(), first.results, second.results, position_id in watch.closing) == ([], (), (), False)
    assert health == [("health", f"Position {position_id} (swinger AAPL): its sell signal from 2026-11-06 couldn't "
                                 "go out that day and nothing was sent, so its stop and target still work. It's "
                                 "dropped at today's open; swinger sells it if it signals again.")]

def test_signal_handoff_from_earlier_today_is_still_retried(conn, alerts, health):
    """Keep retrying a signal sell handed to the sweep earlier in the same session"""
    sample = bracket_position(conn, add_strategy(conn, "swinger", "swing"), holding_type="swing")
    watch = ExitWatch()
    watch.start(sample["position"]["position_id"], "signal", OPEN + timedelta(minutes=5))

    report = sweep(conn, FakeExitBroker(sample["orders"], positions={"AAPL": 10}), MIDDAY, watch)

    assert ([result.status for result in report.results], health) == (["sent"], [])

def test_rejected_signal_sell_from_an_earlier_session_keeps_retrying(conn, alerts, health):
    """Keep retrying a signal sell that already went out and was rejected on an earlier day: its stop and target
    are cancelled, so it must close"""
    sample = bracket_position(conn, add_strategy(conn, "swinger", "swing"), holding_type="swing",
                              opened_at=datetime(2026, 11, 6, 15, 0))
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10}, sell_error=OrderRejected("halted"))
    watch = ExitWatch()
    close_position(sample["position"], "signal", conn, broker, now=FRIDAY_AFTERNOON, watch=watch, sleep=[].append)
    broker.sell_error = None

    report = sweep(conn, broker, OPEN + timedelta(minutes=1), watch)

    assert ([result.status for result in report.results], health) == (["sent"], [])

def swing_from_friday(conn) -> dict:
    """A "swinger" holding 10 AAPL from a bracket buy on Friday; returns bracket_position's sample"""
    return bracket_position(conn, add_strategy(conn, "swinger", "swing"), holding_type="swing",
                            opened_at=datetime(2026, 11, 6, 15, 0))

def test_handoff_whose_close_started_cancelling_is_never_dropped(conn, alerts, health):
    """Keep retrying a handoff from an earlier session once its close started cancelling the stop and target (here
    the cancels never finished), since they may be gone: an unprotected position must close"""
    sample = swing_from_friday(conn)
    legs = [order for order in sample["orders"] if order.side == "sell"]
    broker = FakeExitBroker(sample["orders"], positions={"AAPL": 10},
                            polls={leg.alpaca_order_id: [replace(leg, status="pending_cancel")] for leg in legs})
    watch, position_id = ExitWatch(), sample["position"]["position_id"]
    close_position(sample["position"], "signal", conn, broker, now=FRIDAY_AFTERNOON, watch=watch, sleep=[].append)

    report = sweep(conn, broker, OPEN + timedelta(minutes=1), watch)

    assert ([result.status for result in report.results], position_id in watch.closing, health) == (
        ["cancel_pending"], True, [])

def test_untouched_handoff_whose_legs_no_longer_work_keeps_retrying(conn, alerts, health):
    """Keep retrying an untouched handoff from an earlier session whose stop or target isn't working any more, since
    nothing protects the position"""
    sample = swing_from_friday(conn)
    stop = next(order for order in sample["orders"] if order.order_type == "stop")
    stop_id = conn.execute("SELECT order_id FROM orders WHERE alpaca_order_id = ?", stop.alpaca_order_id).fetchone()[0]
    update_order_from_broker(conn, stop_id, stop.alpaca_order_id, "canceled", 0, None)
    watch = ExitWatch()
    watch.start(sample["position"]["position_id"], "signal", FRIDAY_AFTERNOON)

    report = sweep(conn, FakeExitBroker(sample["orders"], positions={"AAPL": 10}), OPEN + timedelta(minutes=1), watch)

    assert ([result.status for result in report.results], health) == (["sent"], [])

def test_handoff_renewed_by_a_signal_today_is_kept(conn, alerts, health):
    """Keep a close first handed over on an earlier day once a newer signal handed it over again today"""
    sample = swing_from_friday(conn)
    position_id = sample["position"]["position_id"]
    signal_id = add_signal(conn, sample["position"]["strategy_id"], OPEN)
    watch = ExitWatch()
    watch.start(position_id, "signal", FRIDAY_AFTERNOON)
    watch.start(position_id, "signal", OPEN + timedelta(minutes=1), signal_id=signal_id)

    report = sweep(conn, FakeExitBroker(sample["orders"], positions={"AAPL": 10}), OPEN + timedelta(minutes=2), watch)

    assert ([result.status for result in report.results], health) == (["sent"], [])
    assert [row.signal_id for row in sell_rows(conn, position_id)] == [signal_id]

def test_handoff_made_exactly_at_the_open_is_kept(conn, alerts, health):
    """Keep a handoff made at the session's open: it's this session's, not an earlier one's"""
    sample = swing_from_friday(conn)
    watch = ExitWatch()
    watch.start(sample["position"]["position_id"], "signal", OPEN)

    report = sweep(conn, FakeExitBroker(sample["orders"], positions={"AAPL": 10}), OPEN + timedelta(minutes=1), watch)

    assert ([result.status for result in report.results], health) == (["sent"], [])

def test_end_of_day_close_from_an_earlier_session_is_never_dropped(conn, alerts, health):
    """Drop only signal handoffs: a close started for another reason keeps going"""
    sample = swing_from_friday(conn)
    watch = ExitWatch()
    watch.start(sample["position"]["position_id"], "end_of_day", FRIDAY_AFTERNOON)

    report = sweep(conn, FakeExitBroker(sample["orders"], positions={"AAPL": 10}), OPEN + timedelta(minutes=1), watch)

    assert ([result.status for result in report.results], health) == (["sent"], [])

def test_dropped_handoff_closes_on_its_strategys_next_signal(conn, alerts, health):
    """Sell a dropped handoff's position with the new signal when its strategy signals again"""
    sample = swing_from_friday(conn)
    position_id = sample["position"]["position_id"]
    broker, watch = FakeExitBroker(sample["orders"], positions={"AAPL": 10}), ExitWatch()
    watch.start(position_id, "signal", FRIDAY_AFTERNOON)
    sweep(conn, broker, OPEN + timedelta(minutes=1), watch)
    signal_id = add_signal(conn, sample["position"]["strategy_id"], OPEN)

    close_position(sample["position"], "signal", conn, broker, now=OPEN + timedelta(minutes=2), watch=watch,
                   sleep=[].append, signal_id=signal_id)

    assert [row.signal_id for row in sell_rows(conn, position_id)] == [signal_id]

def test_bug_checking_an_old_handoff_keeps_it_closing(conn, alerts, health, monkeypatch):
    """Keep closing a handoff whose drop check hit a bug, and the sweep goes on"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("exits.sweep.get_position_orders", broken)
    sample = swing_from_friday(conn)
    watch = ExitWatch()
    watch.start(sample["position"]["position_id"], "signal", FRIDAY_AFTERNOON)

    report = sweep(conn, FakeExitBroker(sample["orders"], positions={"AAPL": 10}), OPEN + timedelta(minutes=1), watch)

    assert ([result.status for result in report.results], health) == (["sent"], [])

def test_bug_alerting_a_dropped_handoff_keeps_it_closing_as_a_signal_sell(conn, alerts, monkeypatch):
    """Keep closing a handoff, still as a signal sell, when the alert dropping it hits a bug: the close is forgotten
    only once that alert is out"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("exits.sweep.send", broken)
    sample = swing_from_friday(conn)
    position_id = sample["position"]["position_id"]
    broker, watch = FakeExitBroker(sample["orders"], positions={"AAPL": 10}), ExitWatch()
    watch.start(position_id, "signal", FRIDAY_AFTERNOON)

    report = sweep(conn, broker, OPEN + timedelta(minutes=1), watch)

    assert ([result.status for result in report.results], broker.sells()) == (["sent"], [("AAPL", 10)])
    assert [row.exit_reason for row in sell_rows(conn, position_id)] == ["signal"]

def test_failed_close_that_then_waits_sends_no_recovery(conn, alerts, monkeypatch):
    """Send the recovery only once the failing position's close really goes through, not when it only waits (no share
    count here)"""
    (first, _, _), broker = three_holders(conn)
    failing_alpha(monkeypatch, first, [RuntimeError("boom")])
    watch, position_id = ExitWatch(), first["position"]["position_id"]
    sweep(conn, broker, CLOSE_START, watch)
    broker.positions_error = alpaca_unavailable()
    sweep(conn, broker, CLOSE_START + timedelta(minutes=1), watch)
    waiting = [alert for alert in alerts if "works again" in alert]
    broker.positions_error = None

    sweep(conn, broker, CLOSE_START + timedelta(minutes=2), watch)

    assert (waiting, [alert for alert in alerts if "works again" in alert]) == (
        [], [f"Closing position {position_id} (alpha AAPL, end_of_day) works again: sent."])

def test_failing_close_whose_position_closed_elsewhere_sends_no_recovery(conn, alerts, monkeypatch):
    """Forget a failing close without a recovery once its position closed some other way (its stop filled)"""
    (first, _, _), broker = three_holders(conn)
    failing_alpha(monkeypatch, first, [RuntimeError("boom")])
    watch, position_id = ExitWatch(), first["position"]["position_id"]
    sweep(conn, broker, MIDDAY, watch)
    watch.start(position_id, "signal", MIDDAY)
    conn.execute("UPDATE positions SET [status] = 'closed', closed_at = ?, exit_reason = 'stop_loss', "
                 "realized_pnl = 0 WHERE position_id = ?", (MIDDAY, position_id))

    sweep(conn, broker, MIDDAY + timedelta(minutes=1), watch)

    assert ([alert for alert in alerts if "works again" in alert], watch.failing_closes) == ([], set())

def test_two_failing_closes_alert_once_each(conn, alerts, monkeypatch):
    """Alert each failing position once, not one alert for all"""
    three_holders_sample, broker = three_holders(conn)

    def close(position, *args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("exits.sweep.close_position", close)
    watch = ExitWatch()

    for minute in range(2):
        sweep(conn, broker, CLOSE_START + timedelta(minutes=minute), watch)

    assert len([alert for alert in alerts if "hit a bug" in alert]) == len(three_holders_sample)
