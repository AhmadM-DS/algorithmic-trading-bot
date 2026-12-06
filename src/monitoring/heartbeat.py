"""
heartbeat.py
Save one heartbeat (the process's health readings and, when a trading cycle ran, that cycle's report) and archive
old heartbeats by the hour
"""

#Standard Library
from datetime import timedelta

#Local Imports
from logger import health_log
from storage.health import delete_rolled_up, insert_health_status, rollup_hours

def beat(conn, reader, clients, report, now):
    """Read the process's health and save it as one health_status row; the caller commits

    api_calls is the clients' calls in the last window (filled between cycles too); the cycle's own count is only
    logged, with its length. Errors are the cycle's, 0 when no cycle ran.

    Parameters:
        conn (Connection): An open database connection
        reader (HealthReader): From monitoring.start
        clients (iterable): The Alpaca clients built through alpaca_client
        report (CycleReport | None): The cycle that ran since the last heartbeat, None when none did
        now (datetime): The time now, timezone-aware; saved as recorded_at

    Returns:
        The HealthReading that was saved
    """
    reading = reader.read(conn, clients)
    if report is not None:
        health_log.info(f"Cycle took {report.seconds}s: {report.tickers_checked} tickers ({report.tickers_bad} bad), "
                        f"{report.errors} errors, {report.api_calls} Alpaca calls")
    insert_health_status(conn, {
        "process": reading.process, "recorded_at": now, "cpu_pct": reading.cpu_pct,
        "memory_pct": reading.memory_pct, "disk_pct": reading.disk_pct,
        "cycle_seconds": None if report is None else report.seconds,
        "tickers_checked": None if report is None else report.tickers_checked,
        "tickers_bad": None if report is None else report.tickers_bad,
        "api_calls": reading.api_calls, "rate_limit_remaining": reading.rate_limit_remaining,
        "errors": 0 if report is None else report.errors,
        "db_used_mb": reading.db_used_mb, "db_max_mb": reading.db_max_mb,
    })
    return reading

def rollup(conn, now, raw_days: int) -> tuple:
    """Archive every hour of heartbeats that ended over an hour ago, then delete archived raw rows older than
    raw_days; the caller commits both together

    Parameters:
        conn (Connection): An open database connection
        now (datetime): The time now, timezone-aware
        raw_days (int): HEALTH_RAW_DAYS

    Returns:
        (hourly rows added, raw rows deleted)
    """
    rolled = rollup_hours(conn, now)
    deleted = delete_rolled_up(conn, now - timedelta(days=raw_days))
    return rolled, deleted
