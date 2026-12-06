"""
test_app_stream_upkeep.py
Integration tests for the fill stream's minute upkeep (6.5 D2, 6.2a T1): its heartbeat, resending its failed Discord
messages, and its own daily failed-message report
"""

#Standard Library
from datetime import datetime

#Third Party Libraries
import pyodbc

#Local Imports
from app.stream_upkeep import StreamUpkeep
from app_samples import Connector, HealthReaderFake, at, bot_state, criticals
from cycle_samples import Notes

DOWN = pyodbc.OperationalError("08001", "TCP Provider: No connection could be made")

def upkeep(conn, *, notes=None, retries=None, reports=None, connect=None, **settings) -> StreamUpkeep:
    """A StreamUpkeep on the test database with fakes; settings change the app settings"""
    return StreamUpkeep(health_reader=HealthReaderFake(process="fill_stream"), clients=(object(),),
                        settings=bot_state(**settings).settings, connect=connect or Connector(conn),
                        notify=(notes or Notes()).send,
                        retry=lambda: (retries if retries is not None else []).append(1) or 0,
                        report_failed=lambda: (reports if reports is not None else []).append(1) or 0)

def stream_beats(conn) -> list:
    """Every fill stream heartbeat as (recorded_at, cycle_seconds, errors), oldest first"""
    return [tuple(row) for row in conn.execute(
        "SELECT recorded_at, cycle_seconds, errors FROM health_status WHERE process = 'fill_stream' "
        "ORDER BY health_status_id").fetchall()]

def test_each_minute_saves_a_fill_stream_heartbeat_and_resends_failed_messages(bot_conn):
    """Save one fill_stream heartbeat with no cycle values and resend failed messages, every minute"""
    retries = []
    run = upkeep(bot_conn, retries=retries)

    run(at("10:00"))
    run(at("10:01"))

    assert stream_beats(bot_conn) == [(datetime(2026, 11, 25, 15, 0), None, 0),
                                      (datetime(2026, 11, 25, 15, 1), None, 0)]
    assert len(retries) == 2

def test_failed_message_report_goes_out_once_a_day_from_its_time(bot_conn):
    """Report the fill stream's own failed messages once a day from NOTIFY_FAILED_REPORT_TIME"""
    reports = []
    run = upkeep(bot_conn, reports=reports, NOTIFY_FAILED_REPORT_TIME="16:30")

    for minute in ("16:29", "16:30", "16:31"):
        run(at(minute))

    assert len(reports) == 1

def test_heartbeat_that_cant_be_saved_is_alerted_once_and_its_recovery_once(bot_conn):
    """Alert once while the heartbeat can't be saved, keep resending, and alert when it's saved again"""
    notes, retries = Notes(), []
    run = upkeep(bot_conn, notes=notes, retries=retries, connect=Connector(bot_conn, errors=[DOWN, DOWN]))

    for minute in ("10:00", "10:01", "10:02"):
        run(at(minute))

    assert [message.rstrip(".").split(":")[0] for message in criticals(notes)] == [
        "The fill stream couldn't save its heartbeat", "The fill stream's heartbeat is saved again"]
    assert len(retries) == 3

def test_heartbeat_queries_wait_at_most_health_query_seconds(bot_conn):
    """Give the heartbeat's connection a query timeout, so a lock on health_status can't hold up the catch-up"""
    connector = Connector(bot_conn)

    upkeep(bot_conn, connect=connector, HEALTH_QUERY_SECONDS=7)(at("10:00"))

    assert connector.conn.timeout == 7
