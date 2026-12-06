"""
health.py
Write to the data_health and health_status tables and read the database's own size
"""

#Standard Library
from datetime import datetime, timedelta, timezone

#Third Party Libraries
import pandas as pd

#Local Imports
from logger import db_log
from storage.connections import to_db_time
from storage.watchlist import get_or_create_ticker
from data.market_calendar import NEW_YORK

def insert_data_health(conn, ticker, row):
    """Insert one data_health row from quality.check_candles

    Gets or creates the ticker first (first_seen = the New York date of checked_at).
    No duplicate handling: the table has no UNIQUE constraint. The caller commits.

    Parameters:
        conn (Connection): An open database connection
        ticker (str): The ticker symbol
        row (dict): A row from check_candles; keys match the data_health columns
    """
    ticker_id = get_or_create_ticker(conn, ticker, pd.Timestamp(row["checked_at"]).tz_convert(NEW_YORK).date())
    conn.cursor().execute(
        "INSERT INTO data_health (checked_at, time_frame, missing_candles, stale_last_timestamp, zero_volume, "
        "duplicates, empty_values, lag_seconds, market_data_plan, [status], ticker_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (to_db_time(row["checked_at"]), row["time_frame"], row["missing_candles"],
         to_db_time(row["stale_last_timestamp"]), row["zero_volume"], row["duplicates"], row["empty_values"],
         row["lag_seconds"], row["market_data_plan"], row["status"], ticker_id),
    )
    db_log.debug(f"data_health saved: {ticker} {row['time_frame']} {row['status']}")

HEALTH_STATUS_COLUMNS = ("process", "recorded_at", "cpu_pct", "memory_pct", "disk_pct", "cycle_seconds",
                         "tickers_checked", "tickers_bad", "api_calls", "rate_limit_remaining", "errors", "db_used_mb",
                         "db_max_mb")

def insert_health_status(conn, row: dict):
    """Insert one heartbeat row; the caller commits

    Parameters:
        conn (Connection): An open database connection
        row (dict): A value for each of HEALTH_STATUS_COLUMNS; recorded_at is timezone-aware (saved as UTC), and a
            reading that failed or a cycle that didn't run is None
    """
    values = dict(row, recorded_at=to_db_time(row["recorded_at"]))
    conn.cursor().execute(
        f"INSERT INTO health_status ({', '.join(HEALTH_STATUS_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(HEALTH_STATUS_COLUMNS))})",
        tuple(values[column] for column in HEALTH_STATUS_COLUMNS),
    )

def last_heartbeats(conn) -> dict:
    """Return each process's newest heartbeat time

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {process: timezone-aware UTC datetime}; a process that never beat is left out
    """
    rows = conn.cursor().execute(
        "SELECT process, MAX(recorded_at) AS newest FROM health_status GROUP BY process"
    ).fetchall()
    return {row.process: row.newest.replace(tzinfo=timezone.utc) for row in rows}

def _hour_start(now) -> datetime:
    """Return the start of now's UTC hour as naive UTC"""
    return to_db_time(now).replace(minute=0, second=0, microsecond=0)

ROLLUP_WAIT = timedelta(hours=1)
"""How long after an hour ends it's rolled up: a heartbeat is stamped before its save, so one saved late still lands
in an hour that isn't archived yet"""

def rollup_hours(conn, now) -> int:
    """Roll every UTC hour of heartbeats that ended over ROLLUP_WAIT ago and isn't in health_status_hourly yet into
    one row per process and hour; the caller commits

    Any age counts, so a night the job didn't run is caught up; the hour now is in and the one before are never
    touched.

    Parameters:
        conn (Connection): An open database connection
        now (datetime): The time now, timezone-aware; also saved as rolled_up_at

    Returns:
        How many hourly rows were added
    """
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO health_status_hourly (process, hour_start, beats, cycles, cpu_pct_min, cpu_pct_avg, "
        "cpu_pct_max, memory_pct_min, memory_pct_avg, memory_pct_max, disk_pct_min, disk_pct_avg, disk_pct_max, "
        "cycle_seconds_min, cycle_seconds_avg, cycle_seconds_max, api_calls_max, rate_limit_remaining_min, errors, "
        "db_used_mb_max, db_max_mb, rolled_up_at) "
        "SELECT h.process, h.hour_start, COUNT(h.health_status_id), COUNT(h.cycle_seconds), MIN(h.cpu_pct), "
        "AVG(h.cpu_pct), MAX(h.cpu_pct), MIN(h.memory_pct), AVG(h.memory_pct), MAX(h.memory_pct), MIN(h.disk_pct), "
        "AVG(h.disk_pct), MAX(h.disk_pct), MIN(h.cycle_seconds), AVG(h.cycle_seconds), MAX(h.cycle_seconds), "
        "MAX(h.api_calls), MIN(h.rate_limit_remaining), SUM(h.errors), MAX(h.db_used_mb), MAX(h.db_max_mb), ? "
        "FROM (SELECT health_status_id, process, cpu_pct, memory_pct, disk_pct, cycle_seconds, api_calls, "
        "      rate_limit_remaining, errors, db_used_mb, db_max_mb, "
        "      DATEADD(hour, DATEDIFF(hour, 0, recorded_at), 0) AS hour_start "
        "      FROM health_status WHERE recorded_at < ?) h "
        "WHERE NOT EXISTS (SELECT 1 FROM health_status_hourly r "
        "                  WHERE r.process = h.process AND r.hour_start = h.hour_start) "
        "GROUP BY h.process, h.hour_start",
        (to_db_time(now), _hour_start(now) - ROLLUP_WAIT),
    )
    return cursor.rowcount

def delete_rolled_up(conn, older_than) -> int:
    """Delete raw heartbeats older than a cutoff, but only those whose hour is already in health_status_hourly, so
    nothing is lost before it's archived; the caller commits

    Parameters:
        conn (Connection): An open database connection
        older_than (datetime): The cutoff, timezone-aware

    Returns:
        How many raw rows were deleted
    """
    cursor = conn.cursor()
    cursor.execute(
        "DELETE h FROM health_status h "
        "WHERE h.recorded_at < ? "
        "AND EXISTS (SELECT 1 FROM health_status_hourly r WHERE r.process = h.process "
        "            AND r.hour_start = DATEADD(hour, DATEDIFF(hour, 0, h.recorded_at), 0))",
        (to_db_time(older_than),),
    )
    return cursor.rowcount

def database_size(conn) -> tuple:
    """Return the space the database's data files use and the most it may grow to, in MB

    Only data files count (not the log), as Azure's size limit does. The max comes from the server, never a fixed
    number, so a tier change moves it by itself.

    Parameters:
        conn (Connection): An open database connection

    Returns:
        (used_mb, max_mb); max_mb is None when the server reports no limit (SQL Express gives NULL, unlimited is -1)
    """
    row = conn.cursor().execute(
        "SELECT CAST(SUM(CAST(FILEPROPERTY(name, 'SpaceUsed') AS BIGINT)) * 8 / 1024 AS INT) AS used_mb, "
        "CAST(DATABASEPROPERTYEX(DB_NAME(), 'MaxSizeInBytes') AS BIGINT) AS max_bytes "
        "FROM sys.database_files WHERE type = 0"
    ).fetchone()
    max_mb = row.max_bytes // (1024 * 1024) if row.max_bytes and row.max_bytes > 0 else None
    return row.used_mb, max_mb
