"""
test_fill_stream.py
Integration tests for fills.stream.FillStream: one message in, rows and alerts out, never a crash
"""

#Standard Library
from datetime import datetime, timezone
from decimal import Decimal
import threading
from types import SimpleNamespace

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from app_samples import lifecycle
from credentials import MissingSecret
from execution.broker import BrokerOrder, BrokerUnavailable
from fill_samples import CommitCounter, add_bracket, add_strategy, message, positions
from fills.stream import FillStream
from storage.connections import DatabaseNotConfigured

class KeepOpen(CommitCounter):
    """The test connection, which the stream may 'close' without ending the test's transaction"""

    def close(self):
        pass

class BrokenConnection:
    """A connection whose every query fails, like a database that went away"""

    def cursor(self):
        raise pyodbc.OperationalError("08S01", "communication link failure")

    def close(self):
        pass

class UnclosableConnection(BrokenConnection):
    """A broken connection that also fails to close"""

    def close(self):
        raise pyodbc.OperationalError("08S01", "communication link failure")

class SilentBroker:
    """A broker with nothing to report"""

    def get_fill_activities(self, since):
        return []

    def get_order(self, alpaca_order_id):
        return None

class LegsCanceled(SilentBroker):
    """A broker reporting every looked-up order as canceled"""

    def get_order(self, alpaca_order_id):
        return BrokerOrder(alpaca_order_id, "leg", "sell", "limit", "day", "canceled", 10, 0, None, None,
                           Decimal("5.20"))

class DownBroker(SilentBroker):
    """A broker Alpaca isn't answering for"""

    def get_fill_activities(self, since):
        raise BrokerUnavailable("No answer from Alpaca: read timed out")

def no_password():
    """Stands in for get_connection when DB_PASSWORD isn't in the secret store"""
    raise MissingSecret("DB_PASSWORD isn't in the keyring (service 'noctis-dev')")

def no_database_name():
    """Stands in for get_connection when DB_NAME is missing from the settings file"""
    raise DatabaseNotConfigured("DB_NAME is missing or blank in the settings file")

NOT_CONFIGURED = [(no_password, "DB_PASSWORD isn't in"), (no_database_name, "DB_NAME is missing")]

@pytest.fixture
def sent():
    return []

def make_stream(conn, sent, broker=None, connect=None):
    def notify(kind, text, asset=None):
        sent.append((kind, text))

    return FillStream(broker or SilentBroker(), connect=connect or (lambda: conn), notify=notify, process="fill_stream")

def test_message_is_saved_and_handled(bot_conn, sent):
    """Turn a stream fill into its raw row, trade and position with no alerts"""
    add_bracket(bot_conn, add_strategy(bot_conn))
    stream = make_stream(KeepOpen(bot_conn), sent)

    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, average="5.01",
                                  execution_id="exec-buy-1", fill_quantity=10, price="5.01"))

    assert (len(positions(bot_conn)), sent) == (1, [])

def test_unreadable_message_is_kept_raw_and_alerted(bot_conn, sent):
    """Save a message the parser can't read, raw, and send one critical alert"""
    stream = make_stream(KeepOpen(bot_conn), sent)

    stream.handle_message({"event": "something_new", "execution_id": "x-1"})

    saved = bot_conn.execute("SELECT event_type, raw_json FROM broker_events WHERE execution_id = 'x-1'").fetchone()
    assert (saved.event_type, "something_new" in saved.raw_json) == ("something_new", True)
    assert [channel for channel, _ in sent] == ["critical"]

def test_database_outage_alerts_and_keeps_listening(sent):
    """Alert and drop the connection instead of raising when the database is unreachable"""
    stream = make_stream(BrokenConnection(), sent)

    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, execution_id="exec-1",
                                  fill_quantity=10, price="5.01"))

    assert stream.stream_conn is None
    assert sent[0][0] == "critical" and "catch-up" in sent[0][1]

def test_broken_connection_that_wont_close_is_logged_and_dropped(sent, caplog):
    """Log a broken stream connection that fails to close, and still drop it so the next message opens a new one"""
    stream = make_stream(UnclosableConnection(), sent)

    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, execution_id="exec-1",
                                  fill_quantity=10, price="5.01"))

    assert stream.stream_conn is None
    assert "Couldn't close the broken stream connection" in caplog.text

def test_each_alert_is_sent_once_per_run(sent):
    """Send a repeated alert (a fill retried every minute) only the first time"""
    stream = make_stream(BrokenConnection(), sent)

    stream.send_alerts([("critical", "same problem", None)])
    stream.send_alerts([("critical", "same problem", None)])

    assert sent == [("critical", "same problem")]

def test_catch_up_that_finds_something_is_logged_as_a_bot_event(bot_conn, sent):
    """Write a fill_catch_up bot_events row when the catch-up recorded anything"""
    add_bracket(bot_conn, add_strategy(bot_conn))
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, execution_id="exec-1",
                                  fill_quantity=10, price="5.01"))

    make_stream(KeepOpen(bot_conn), sent, LegsCanceled()).catch_up_once()

    event = bot_conn.execute("SELECT details FROM bot_events WHERE event_type = 'fill_catch_up'").fetchone()
    assert "2 status changes" in event.details

def test_catch_up_that_fails_unexpectedly_rolls_back_and_alerts(bot_conn, sent, monkeypatch, caplog):
    """Roll back a catch-up that raised something unexpected, log its type and alert once"""
    conn = KeepOpen(bot_conn)

    def broken(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr("fills.stream.catch_up", broken)

    make_stream(conn, sent).catch_up_once()

    assert conn.rollbacks == 1
    assert sent == [("critical", "The fill stream's catch-up failed (RuntimeError: bug). It tries again every minute.")]
    assert "Catch-up failed: RuntimeError: bug" in caplog.text

def test_catch_up_without_the_database_says_it_tries_again(sent):
    """Say the catch-up tries again every minute when it can't reach the database"""
    def down():
        raise pyodbc.OperationalError("08001", "server not found")

    make_stream(None, sent, connect=down).catch_up_once()

    assert sent == [("critical", "The fill stream can't reach the database for its catch-up "
                                 "(OperationalError: ('08001', 'server not found')). It tries again every minute.")]

def test_catch_up_without_the_database_is_alerted_once_and_its_recovery_once(bot_conn, sent):
    """Alert the first catch-up that can't reach the database, stay quiet while it stays down (even when the error
    text changes), say once when it's back, and alert again if it goes down again"""
    answers = [pyodbc.OperationalError("08001", "server not found"), pyodbc.OperationalError("08S01", "link failure"),
               KeepOpen(bot_conn), pyodbc.OperationalError("08001", "server not found")]

    def connect():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    stream = make_stream(None, sent, connect=connect)

    for _ in range(4):
        stream.catch_up_once()

    down = ("critical", "The fill stream can't reach the database for its catch-up "
                        "(OperationalError: ('08001', 'server not found')). It tries again every minute.")
    assert sent == [down, ("critical", "The fill stream's catch-up reaches the database again."), down]

def test_failing_catch_up_is_alerted_once_and_its_recovery_once(bot_conn, sent, monkeypatch):
    """Alert the first catch-up that fails, stay quiet while it keeps failing (even with a new error), say once when
    one works again, and alert again if it fails again"""
    answers = [RuntimeError("bug"), ValueError("other bug"), None, RuntimeError("bug")]

    def flaky(*args, **kwargs):
        answer = answers.pop(0)
        if answer is not None:
            raise answer
        return SimpleNamespace(found_anything=False, alerts=[])

    monkeypatch.setattr("fills.stream.catch_up", flaky)
    stream = make_stream(KeepOpen(bot_conn), sent)

    for _ in range(4):
        stream.catch_up_once()

    failed = ("critical", "The fill stream's catch-up failed (RuntimeError: bug). It tries again every minute.")
    assert sent == [failed, ("critical", "The fill stream's catch-up runs to the end again."), failed]

def scripted(monkeypatch, *answers):
    """Make each catch-up raise or return the next answer (None for a run that finds nothing)"""
    answers = list(answers)

    def catch_up(*args, **kwargs):
        answer = answers.pop(0)
        if answer is not None:
            raise answer
        return SimpleNamespace(found_anything=False, alerts=[])

    monkeypatch.setattr("fills.stream.catch_up", catch_up)

def connections(*answers):
    """Return a connect that raises or returns the next answer"""
    answers = list(answers)

    def connect():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return connect

DATABASE_DOWN = ("critical", "The fill stream can't reach the database for its catch-up "
                             "(OperationalError: ('08001', 'server not found')). It tries again every minute.")
RUN_FAILED = ("critical", "The fill stream's catch-up failed (RuntimeError: bug). It tries again every minute.")

def test_catch_up_that_connects_but_fails_doesnt_say_the_database_is_back(bot_conn, sent, monkeypatch):
    """Say the database is back only after a catch-up runs to the end, not as soon as a connection opens"""
    scripted(monkeypatch, RuntimeError("bug"))
    stream = make_stream(None, sent, connect=connections(pyodbc.OperationalError("08001", "server not found"),
                                                          KeepOpen(bot_conn)))

    for _ in range(2):
        stream.catch_up_once()

    assert sent == [DATABASE_DOWN, RUN_FAILED]

def test_alpaca_down_neither_alerts_nor_ends_a_catch_up_failure(bot_conn, sent, monkeypatch):
    """Leave a failing catch-up marked failing through a run Alpaca didn't answer, and say it recovered only after a
    run that reaches the end"""
    scripted(monkeypatch, RuntimeError("bug"), BrokerUnavailable("No answer from Alpaca"), None)
    stream = make_stream(KeepOpen(bot_conn), sent)

    stream.catch_up_once()
    stream.catch_up_once()
    after_alpaca_down = list(sent)
    stream.catch_up_once()

    assert after_alpaca_down == [RUN_FAILED]
    assert sent == [RUN_FAILED, ("critical", "The fill stream's catch-up runs to the end again.")]

def test_failing_again_after_the_database_returns_is_not_alerted_twice(bot_conn, sent, monkeypatch):
    """Stay quiet when a catch-up that was failing fails again once the database is back, and say once each when
    both work"""
    scripted(monkeypatch, RuntimeError("bug"), RuntimeError("bug"), None)
    stream = make_stream(None, sent, connect=connections(KeepOpen(bot_conn), pyodbc.OperationalError(
        "08001", "server not found"), KeepOpen(bot_conn), KeepOpen(bot_conn)))

    for _ in range(4):
        stream.catch_up_once()

    assert sent == [RUN_FAILED, DATABASE_DOWN, ("critical", "The fill stream's catch-up reaches the database again."),
                    ("critical", "The fill stream's catch-up runs to the end again.")]

def test_catch_up_whose_connection_wont_close_logs_and_goes_on(bot_conn, sent, caplog):
    """Log a catch-up connection that fails to close instead of raising out of the catch-up loop"""
    class WontClose(KeepOpen):
        def close(self):
            raise pyodbc.OperationalError("08S01", "communication link failure")

    make_stream(WontClose(bot_conn), sent).catch_up_once()

    assert sent == []
    assert "Couldn't close the catch-up's connection" in caplog.text

def test_catch_up_with_alpaca_down_only_logs(bot_conn, sent):
    """Skip the catch-up quietly when Alpaca doesn't answer; the next one tries again"""
    stream = make_stream(KeepOpen(bot_conn), sent, DownBroker())

    stream.catch_up_once()

    assert sent == []

@pytest.mark.parametrize("connect, text", NOT_CONFIGURED)
def test_database_not_configured_alerts_and_keeps_listening(sent, connect, text):
    """Alert instead of raising when a message arrives and DB_PASSWORD or a database setting is missing"""
    stream = make_stream(None, sent, connect=connect)

    stream.handle_message(message("fill", "alpaca-buy-1", status="filled", filled=10, execution_id="exec-1",
                                  fill_quantity=10, price="5.01"))

    assert stream.stream_conn is None
    assert sent[0][0] == "critical" and text in sent[0][1]

@pytest.mark.parametrize("connect, text", NOT_CONFIGURED)
def test_unreadable_message_without_a_configured_database_is_still_alerted(sent, connect, text):
    """Alert an unreadable message instead of raising when it can't be saved for lack of DB_PASSWORD or a setting"""
    stream = make_stream(None, sent, connect=connect)

    stream.handle_message({"event": "something_new", "execution_id": "x-1"})

    assert [channel for channel, _ in sent] == ["critical"]

@pytest.mark.parametrize("connect, text", NOT_CONFIGURED)
def test_catch_up_without_a_configured_database_alerts(sent, connect, text):
    """Alert instead of raising when the catch-up can't connect for lack of DB_PASSWORD or a database setting"""
    stream = make_stream(None, sent, connect=connect)

    stream.catch_up_once()

    assert sent[0][0] == "critical" and text in sent[0][1]

class FakeTradeStream:
    """Stands in for Alpaca's TradingStream: run blocks until stop is set"""

    def __init__(self):
        self.stop = threading.Event()

    def run(self):
        self.stop.wait(5)

def listener_stops_after(stream, seconds):
    """Return a fake sleep that keeps each pause and stops the fake listener once seconds have been slept"""
    sleeps = []

    def sleep(pause):
        sleeps.append(pause)
        if sum(sleeps) >= seconds:
            stream.stream.stop.set()
            for thread in threading.enumerate():
                if thread.name == "trade-updates":
                    thread.join()

    return sleep, sleeps

def test_run_calls_the_upkeep_after_each_catch_up(bot_conn, sent):
    """Run the minute's upkeep with the time now right after each catch-up, until the listener stops"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    order, now = [], datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
    stream.catch_up_once = lambda: order.append("catch_up")
    sleep, sleeps = listener_stops_after(stream, 120)

    with pytest.raises(SystemExit):
        stream.run(upkeep=lambda moment: order.append(("upkeep", moment)), stop=StopAsked(), catch_up_seconds=60,
                   now=lambda: now, sleep=sleep)

    assert order == ["catch_up", ("upkeep", now), "catch_up", ("upkeep", now)]
    assert sum(sleeps) == 120

def broken_upkeep(now):
    """Stands in for an upkeep with a bug: raises every time"""
    raise RuntimeError("upkeep bug")

def test_upkeep_that_raises_never_stops_the_catch_up(bot_conn, sent):
    """Keep catching up every minute when the upkeep raises, and alert its failure once"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    catch_ups = []
    stream.catch_up_once = lambda: catch_ups.append("catch_up")
    sleep, _ = listener_stops_after(stream, 180)

    with pytest.raises(SystemExit):
        stream.run(upkeep=broken_upkeep, stop=StopAsked(), catch_up_seconds=60, sleep=sleep)

    assert len(catch_ups) == 3
    assert [text for kind, text in sent if "upkeep" in text] == [
        "The fill stream's upkeep failed (RuntimeError: upkeep bug); the catch-up goes on."]

def test_listener_that_stops_saves_a_crash_row(bot_conn, sent):
    """Save the fill stream's bot_crashed row before exiting, so its next start says why it restarted"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    stream.catch_up_once = lambda: None
    sleep, _ = listener_stops_after(stream, 60)

    with pytest.raises(SystemExit):
        stream.run(upkeep=lambda now: None, stop=StopAsked(), catch_up_seconds=60, sleep=sleep)

    assert lifecycle(bot_conn, "bot_crashed") == [("fill_stream", None, "the trade-updates listener stopped")]

class StopAsked:
    """Stands in for app.StopFlag: asked to stop with a reason"""

    def __init__(self):
        self.requested, self.reason = False, None

def test_stop_request_ends_the_run_within_a_second_with_its_reason(bot_conn, sent):
    """Return the stop's reason at the next one-second pause instead of waiting out the minute"""
    stream = make_stream(KeepOpen(bot_conn), sent)
    stream.stream = FakeTradeStream()
    stream.catch_up_once = lambda: None
    stop, sleeps = StopAsked(), []

    def sleep(pause):
        sleeps.append(pause)
        stop.requested, stop.reason = True, "SIGINT"

    reason = stream.run(upkeep=lambda now: None, stop=stop, catch_up_seconds=60, sleep=sleep)
    stream.stream.stop.set()

    assert (reason, sleeps) == ("SIGINT", [1])
