"""
test_monitoring_storage.py
Integration tests for storage/health.py's heartbeat functions (database_size, insert_health_status), run as the
bot's role
"""

#Standard Library
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

#Local Imports
from storage.health import database_size, delete_rolled_up, insert_health_status, last_heartbeats, rollup_hours

NEW_YORK = ZoneInfo("America/New_York")

def beat_row(**changes) -> dict:
    """Return one heartbeat row with every value filled; changes replace single values"""
    row = {"process": "bot", "recorded_at": datetime(2026, 12, 7, 15, 30, 5, tzinfo=timezone.utc), "cpu_pct": 12.5,
           "memory_pct": 40.25, "disk_pct": 70.0, "cycle_seconds": 4.21, "tickers_checked": 25, "tickers_bad": 2,
           "api_calls": 31, "rate_limit_remaining": 168, "errors": 1, "db_used_mb": 120, "db_max_mb": 2048}
    row.update(changes)
    return row

def saved_beats(conn) -> list:
    """Return every saved heartbeat as a tuple of its columns, oldest first"""
    return [tuple(row) for row in conn.execute(
        "SELECT process, recorded_at, cpu_pct, memory_pct, disk_pct, cycle_seconds, tickers_checked, tickers_bad, "
        "api_calls, rate_limit_remaining, errors, db_used_mb, db_max_mb FROM health_status "
        "ORDER BY recorded_at").fetchall()]

def test_bot_can_read_the_database_size(bot_conn):
    """Read the used size as bot_role, so the heartbeat works in prod without extra grants"""

    used_mb, max_mb = database_size(bot_conn)

    assert isinstance(used_mb, int) and used_mb > 0
    assert max_mb is None or max_mb > 0

def test_heartbeat_is_saved_with_every_value(bot_conn):
    """Save one heartbeat row with its readings, cycle values and counts as bot_role"""

    insert_health_status(bot_conn, beat_row())

    assert saved_beats(bot_conn) == [("bot", datetime(2026, 12, 7, 15, 30, 5), Decimal("12.50"), Decimal("40.25"),
                                      Decimal("70.00"), Decimal("4.21"), 25, 2, 31, 168, 1, 120, 2048)]

def test_heartbeat_time_is_saved_in_utc(bot_conn):
    """Save a New York heartbeat time as the same moment in UTC"""

    insert_health_status(bot_conn, beat_row(recorded_at=datetime(2026, 12, 7, 10, 30, 5, tzinfo=NEW_YORK)))

    assert saved_beats(bot_conn)[0][1] == datetime(2026, 12, 7, 15, 30, 5)

def test_last_heartbeats_gives_each_process_its_newest_time(bot_conn):
    """Return the newest heartbeat time per process as UTC, leaving out a process that never beat"""
    insert_health_status(bot_conn, beat_row(recorded_at=datetime(2026, 12, 7, 15, 30, tzinfo=timezone.utc)))
    insert_health_status(bot_conn, beat_row(recorded_at=datetime(2026, 12, 7, 15, 31, tzinfo=timezone.utc)))
    insert_health_status(bot_conn, beat_row(process="fill_stream",
                                            recorded_at=datetime(2026, 12, 7, 15, 29, tzinfo=timezone.utc)))

    newest = last_heartbeats(bot_conn)

    assert newest == {"bot": datetime(2026, 12, 7, 15, 31, tzinfo=timezone.utc),
                      "fill_stream": datetime(2026, 12, 7, 15, 29, tzinfo=timezone.utc)}

def test_last_heartbeats_is_empty_before_any_beat(bot_conn):
    """Return no times when no process has beaten yet"""

    newest = last_heartbeats(bot_conn)

    assert newest == {}

def saved_hours(conn) -> list:
    """Return every hourly rollup as a tuple of its values, by process then hour"""
    return [tuple(row) for row in conn.execute(
        "SELECT process, hour_start, beats, cycles, cpu_pct_min, cpu_pct_avg, cpu_pct_max, memory_pct_min, "
        "memory_pct_avg, memory_pct_max, disk_pct_min, disk_pct_avg, disk_pct_max, cycle_seconds_min, "
        "cycle_seconds_avg, cycle_seconds_max, api_calls_max, rate_limit_remaining_min, errors, db_used_mb_max, "
        "db_max_mb, rolled_up_at FROM health_status_hourly ORDER BY process, hour_start").fetchall()]

def at(hour, minute=0) -> datetime:
    """Return Dec 7, 2026 at hour:minute UTC"""
    return datetime(2026, 12, 7, hour, minute, tzinfo=timezone.utc)

def test_rollup_sums_up_a_finished_hour(bot_conn):
    """Roll one finished hour's heartbeats into one row: counts, min / avg / max, peaks and the error total"""
    insert_health_status(bot_conn, beat_row(recorded_at=at(15, 0), cpu_pct=10, memory_pct=40, disk_pct=70,
                                            cycle_seconds=4, api_calls=30, rate_limit_remaining=150, errors=1,
                                            db_used_mb=100))
    insert_health_status(bot_conn, beat_row(recorded_at=at(15, 59), cpu_pct=20, memory_pct=50, disk_pct=70,
                                            cycle_seconds=None, tickers_checked=None, tickers_bad=None,
                                            api_calls=10, rate_limit_remaining=None, errors=2, db_used_mb=110))

    rolled = rollup_hours(bot_conn, at(17, 5))

    assert rolled == 1
    assert saved_hours(bot_conn) == [("bot", datetime(2026, 12, 7, 15, 0), 2, 1, Decimal("10.00"), Decimal("15.00"),
                                      Decimal("20.00"), Decimal("40.00"), Decimal("45.00"), Decimal("50.00"),
                                      Decimal("70.00"), Decimal("70.00"), Decimal("70.00"), Decimal("4.00"),
                                      Decimal("4.00"), Decimal("4.00"), 30, 150, 3, 110, 2048,
                                      datetime(2026, 12, 7, 17, 5))]

def test_rollup_leaves_the_current_hour_and_the_one_before_and_keeps_processes_apart(bot_conn):
    """Roll up only hours that ended over an hour ago, one row per process: the hour now is in and the one before
    are left, so a heartbeat saved late (stamped before its save) is never left out of its hour"""
    insert_health_status(bot_conn, beat_row(recorded_at=at(14, 30)))
    insert_health_status(bot_conn, beat_row(process="fill_stream", recorded_at=at(14, 30)))
    insert_health_status(bot_conn, beat_row(recorded_at=at(15, 59)))
    insert_health_status(bot_conn, beat_row(recorded_at=at(16, 0)))

    rolled = rollup_hours(bot_conn, at(16, 5))

    assert rolled == 2
    assert [(row[0], row[1]) for row in saved_hours(bot_conn)] == [("bot", datetime(2026, 12, 7, 14, 0)),
                                                                   ("fill_stream", datetime(2026, 12, 7, 14, 0))]

def test_second_rollup_adds_nothing(bot_conn):
    """Add nothing for hours already rolled up, so a rerun after a failure is safe"""
    insert_health_status(bot_conn, beat_row(recorded_at=at(15, 30)))
    rollup_hours(bot_conn, at(17, 5))

    rolled = rollup_hours(bot_conn, at(18, 5))

    assert rolled == 0
    assert len(saved_hours(bot_conn)) == 1

def test_rollup_catches_up_hours_from_earlier_days(bot_conn):
    """Roll up hours of any age that were missed, e.g. a night the job didn't run"""
    insert_health_status(bot_conn, beat_row(recorded_at=datetime(2026, 12, 1, 3, 15, tzinfo=timezone.utc)))

    rolled = rollup_hours(bot_conn, at(2, 0))

    assert rolled == 1
    assert saved_hours(bot_conn)[0][1] == datetime(2026, 12, 1, 3, 0)

def test_delete_takes_only_old_rows_whose_hour_is_rolled_up(bot_conn):
    """Delete raw heartbeats older than the cutoff only when their hour is archived; keep the rest"""
    insert_health_status(bot_conn, beat_row(recorded_at=at(3, 10)))
    insert_health_status(bot_conn, beat_row(recorded_at=at(15, 10)))
    rollup_hours(bot_conn, at(17, 5))
    insert_health_status(bot_conn, beat_row(process="fill_stream", recorded_at=at(4, 10)))

    deleted = delete_rolled_up(bot_conn, at(12, 0))

    assert deleted == 1
    assert [(row[0], row[1]) for row in saved_beats(bot_conn)] == [("fill_stream", datetime(2026, 12, 7, 4, 10)),
                                                                   ("bot", datetime(2026, 12, 7, 15, 10))]
