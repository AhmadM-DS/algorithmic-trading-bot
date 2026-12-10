"""
watchlist.py
Read and write the tickers and watchlist_history tables
"""

#Standard Library
from datetime import date
import re

#Third Party Libraries
from pyodbc import IntegrityError

#Local Imports
from logger import db_log, health_log
from storage.connections import is_duplicate_error
from storage.events import SCREENED_EVENT

SCREENER_VERSION_LENGTH = 20
RUN_DETAIL = re.compile(r"\d{4}-\d{2}-\d{2} run (\d+):")

def get_or_create_ticker(conn, ticker, today):
    """Return a ticker's id, creating the ticker if it doesn't exist yet

    first_seen is only set when the ticker is created. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        ticker (str): The ticker symbol
        today (date): The New York trading date, saved as first_seen for a new ticker

    Returns:
        The ticker_id as an int
    """
    cursor = conn.cursor()
    cursor.execute("SELECT ticker_id FROM tickers WHERE ticker = ? ",
                   (ticker,)
                   )
    row = cursor.fetchone()
    if row is not None:
        ticker_id = row[0]
        db_log.debug(f"Successfully retrieved {ticker}")
    else:
        cursor.execute(
            "INSERT INTO tickers (ticker, first_seen) "
            "OUTPUT INSERTED.ticker_id "
            "VALUES (?, ?)",
            (ticker, today)
        )
        ticker_id = cursor.fetchone()[0]
        db_log.info(f"{ticker} succesfully created at {today}")
    return ticker_id

def insert_watchlist_hit(conn, ticker, today, source, selected, *, run_minute: int, screener_version: str):
    """Save one screener hit to watchlist_history

    Creates the ticker first if needed. A repeat of the same (date, ticker, source, run_minute)
    is logged and skipped. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        ticker (str): The ticker symbol
        today (date): The New York trading date of the hit
        source (str): Which screener found it, e.g. "biggest-gainers"
        selected (bool): True if the ticker made the final watchlist
        run_minute (int): The run that found it, in minutes after the open (SCREEN_RUN_MINUTES)
        screener_version (str): SCREENER_VERSION, the filters and source that picked it

    Returns:
        True if saved, False if it was a duplicate

    Raises:
        pyodbc.IntegrityError for any database error other than a duplicate
    """
    cursor = conn.cursor()
    ticker_id = get_or_create_ticker(conn, ticker, today)

    try:
        cursor.execute(
            "INSERT INTO watchlist_history ([date], [source], selected, ticker_id, run_minute, screener_version) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (today, source, selected, ticker_id, run_minute, screener_version)
        )
        db_log.debug(f"Added {ticker} to watchlist_history")
    except IntegrityError as e:
        if is_duplicate_error(e):
            db_log.info(f"Attempted to add duplicate into watchlist_history for {ticker}. See: {e}")
            return False
        raise
    return True

def get_popular_tickers(conn, limit, min_trades, before: date | None = None):
    """Return the best tickers to fill empty watchlist slots

    Ranked by days appeared in the screener before `before`, then by profitable trades (only
    counted once a ticker has min_trades closed trades). Left out: is_active = 0,
    fill_override = 0, and a net loss after min_trades closed trades unless fill_override = 1.

    Parameters:
        conn (Connection): An open database connection
        limit (int): The most tickers to return
        min_trades (int): MIN_TRADES_FOR_POPULAR from constants.py
        before (date | None): Count only screener days before this one (today, so a rebuild matches the
            open's list); None counts every day

    Returns:
        A list of ticker symbols, best first
    """
    cursor = conn.cursor()
    cursor.execute(
        "SELECT TOP (?) s.ticker FROM v_ticker_stats s "
        "CROSS APPLY (SELECT COUNT(DISTINCT w.[date]) AS days FROM watchlist_history w "
        "WHERE w.ticker_id = s.ticker_id AND w.[date] < ?) d "
        "WHERE s.is_active = 1 AND d.days > 0 "
        "AND ISNULL(s.fill_override, "
        "CASE WHEN s.closed_positions >= ? AND s.total_realized_pnl < 0 THEN 0 ELSE 1 END) = 1 "
        "ORDER BY d.days DESC, "
        "CASE WHEN s.closed_positions >= ? THEN s.profitable_trades ELSE 0 END DESC, s.ticker",
        (limit, before or date.max, min_trades, min_trades),
    )
    return [row[0] for row in cursor.fetchall()]

def get_day_hits(conn, day: date) -> list:
    """Return one day's saved screener hits in the order they were saved

    Parameters:
        conn (Connection): An open database connection
        day (date): The New York trading date

    Returns:
        A list of (ticker, selected) tuples; empty when nothing was saved that day
    """
    rows = conn.cursor().execute(
        "SELECT t.ticker, wh.selected FROM watchlist_history wh JOIN tickers t ON t.ticker_id = wh.ticker_id "
        "WHERE wh.[date] = ? ORDER BY wh.watchlist_history_id", (day,)).fetchall()
    return [(row.ticker, bool(row.selected)) for row in rows]

def get_inactive_tickers(conn):
    """Return the tickers that can't be traded (is_active = 0)

    Parameters:
        conn (Connection): An open database connection

    Returns:
        A set of ticker symbols
    """
    cursor = conn.cursor()
    cursor.execute("SELECT ticker FROM tickers WHERE is_active = 0")
    return {row[0] for row in cursor.fetchall()}

def get_ticker_states(conn) -> dict:
    """Return whether every saved ticker is marked tradable

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {ticker: True if is_active = 1}
    """
    rows = conn.cursor().execute("SELECT ticker, is_active FROM tickers").fetchall()
    return {row.ticker: bool(row.is_active) for row in rows}

def set_ticker_active(conn, ticker: str, active: bool):
    """Mark a ticker tradable or not (is_active); fill_override, the admin's switch, is never touched

    Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        ticker (str): The ticker symbol
        active (bool): True if Alpaca can trade it

    Raises:
        LookupError if the ticker isn't saved
    """
    cursor = conn.cursor()
    cursor.execute("UPDATE tickers SET is_active = ? WHERE ticker = ?", (active, ticker))
    if cursor.rowcount != 1:
        raise LookupError(f"Expected 1 ticker named {ticker!r}, updated {cursor.rowcount}")
    db_log.info(f"tickers: {ticker} is_active = {int(active)}")

def screened_detail(day: date, run_minute: int, hits: int, screener_version: str, skipped: str = "") -> str:
    """Return the watchlist_screened detail for one screener run

    Parameters:
        day (date): The New York trading date
        run_minute (int): The run, in minutes after the open
        hits (int): How many hits it found
        screener_version (str): SCREENER_VERSION
        skipped (str): The candidates the screen skipped, by cause; empty for none

    Returns:
        Text like "2026-12-08 run 15: 3 hits, skipped yfinance 2, screener 1.0.0"
    """
    skipped_part = f", skipped {skipped}" if skipped else ""
    return f"{day:%Y-%m-%d} run {run_minute}: {hits} hits{skipped_part}, screener {screener_version}"

def get_screened_runs(conn, day: date) -> frozenset:
    """Return the screener runs done on a day, read from its watchlist_screened rows

    Parameters:
        conn (Connection): An open database connection
        day (date): The New York trading date

    Returns:
        A frozenset of run minutes; a detail that can't be read is logged and left out (that run screens again)
    """
    rows = conn.cursor().execute("SELECT details FROM bot_events WHERE event_type = ? AND details LIKE ?",
                                 (SCREENED_EVENT, f"{day:%Y-%m-%d} run %")).fetchall()
    runs = set()
    for row in rows:
        run = read_run(row.details)
        if run is None:
            health_log.warning(f"Couldn't read the watchlist_screened detail {row.details!r}; that run screens again")
        else:
            runs.add(run)
    return frozenset(runs)

def read_run(detail: str) -> int | None:
    """Return the run a screened_detail names

    Parameters:
        detail (str): A watchlist_screened detail

    Returns:
        The run minute, or None for a detail that doesn't name one
    """
    match = RUN_DETAIL.match(detail)
    return int(match.group(1)) if match else None
