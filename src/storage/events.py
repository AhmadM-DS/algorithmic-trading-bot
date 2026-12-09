"""
events.py
Write to the bot_events table, and read each process's last start, stop and crash, the last digest of each
kind and each strategy's last mode
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime, timezone

#Local Imports
from logger import db_log, redact

BOT_STARTED = "bot_started"
BOT_STOPPED = "bot_stopped"
BOT_CRASHED = "bot_crashed"
LIFECYCLE_EVENTS = (BOT_STARTED, BOT_STOPPED, BOT_CRASHED)
SETTINGS_PROBLEM = "settings_problem"
DIGEST_SENT = "digest_sent"
MODE_CHANGED = "mode_changed"
SCREENED_EVENT = "watchlist_screened"

@dataclass(frozen=True)
class LifecycleEvent:
    """One start, stop or crash row: its id (which came first), when it happened (UTC), its details and, on a start,
    the commit it ran"""
    event_id: int
    occurred_at: datetime
    details: str | None
    git_commit: str | None

def insert_bot_event(conn, event_type: str, details: str | None = None, strategy_id: int | None = None, *,
                     process: str | None = None, git_commit: str | None = None):
    """Save one bot_events row

    occurred_at is filled in by the database (UTC now). Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        event_type (str): What happened, e.g. "strategy_skipped"
        details (str | None): A readable description of the event; every masked value in it is hidden
        strategy_id (int | None): The strategy it's about, or None if it isn't about one
        process (str | None): The process the row is about ("bot", "fill_stream", "watchdog"), None for none
        git_commit (str | None): The 40-character commit a start ran, None otherwise
    """
    conn.cursor().execute(
        "INSERT INTO bot_events (event_type, details, strategy_id, process, git_commit) VALUES (?, ?, ?, ?, ?)",
        (event_type, None if details is None else redact(details), strategy_id, process, git_commit),
    )
    db_log.debug(f"bot_events saved: {event_type} (strategy_id {strategy_id}, process {process})")

def last_lifecycle_events(conn, process: str) -> dict:
    """Return a process's newest start, stop and crash rows (rows saved before migration 017 have no process and
    are left out). The ids say which came first; occurred_at is the database's clock.

    Parameters:
        conn (Connection): An open database connection
        process (str): One of PROCESSES

    Returns:
        {event_type: LifecycleEvent} for each of LIFECYCLE_EVENTS the process has; empty when it has none
    """
    rows = conn.cursor().execute(
        "SELECT event_type, bot_event_id, occurred_at, details, git_commit FROM ("
        "  SELECT event_type, bot_event_id, occurred_at, details, git_commit, "
        "         ROW_NUMBER() OVER (PARTITION BY event_type ORDER BY bot_event_id DESC) AS newest "
        f"  FROM bot_events WHERE process = ? AND event_type IN ({', '.join('?' * len(LIFECYCLE_EVENTS))})) ranked "
        "WHERE newest = 1",
        (process, *LIFECYCLE_EVENTS),
    ).fetchall()
    return {row.event_type: LifecycleEvent(event_id=row.bot_event_id,
                                           occurred_at=row.occurred_at.replace(tzinfo=timezone.utc),
                                           details=row.details, git_commit=row.git_commit)
            for row in rows}

def last_digests(conn) -> dict:
    """Return the newest digest_sent detail of each kind (the detail's first word, e.g. "trades")

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {kind: detail}; empty when no digest was sent
    """
    rows = conn.cursor().execute(
        "SELECT kind, details FROM ("
        "  SELECT LEFT(details, CHARINDEX(' ', details + ' ') - 1) AS kind, details, "
        "         ROW_NUMBER() OVER (PARTITION BY LEFT(details, CHARINDEX(' ', details + ' ') - 1) "
        "                            ORDER BY bot_event_id DESC) AS newest "
        "  FROM bot_events WHERE event_type = ? AND details IS NOT NULL) ranked "
        "WHERE newest = 1",
        (DIGEST_SENT,),
    ).fetchall()
    return {row.kind: row.details for row in rows}

def last_modes(conn) -> dict:
    """Return the newest mode_changed detail of each strategy

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {strategy_id: detail}; a strategy with no mode_changed row is left out
    """
    rows = conn.cursor().execute(
        "SELECT strategy_id, details FROM ("
        "  SELECT strategy_id, details, "
        "         ROW_NUMBER() OVER (PARTITION BY strategy_id ORDER BY bot_event_id DESC) AS newest "
        "  FROM bot_events WHERE event_type = ? AND strategy_id IS NOT NULL) ranked "
        "WHERE newest = 1",
        (MODE_CHANGED,),
    ).fetchall()
    return {row.strategy_id: row.details for row in rows}
