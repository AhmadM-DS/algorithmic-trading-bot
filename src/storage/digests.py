"""
digests.py
Read what the hourly digests and daily summaries report: fills, untaken signals and open positions per strategy,
the day's results, events, rate limit, data checks and shadow outcomes
"""

#Standard Library
from datetime import date, datetime
from decimal import Decimal
from typing import NamedTuple

#Local Imports
from storage.connections import to_db_time

class FillCount(NamedTuple):
    """How many fills one strategy had on one side, for one holding type"""
    strategy: str
    holding_type: str
    side: str
    fills: int

class SignalCount(NamedTuple):
    """How many signals one strategy didn't take on one side, by their first skip reason"""
    strategy: str
    holding_type: str
    side: str
    skip_reason: str
    signals: int

def fill_counts(conn, start: datetime, end: datetime) -> list:
    """Return the fills from start up to (not at) end, counted per strategy, holding type and side; a corrected fill
    counts once (v_trades_current)

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware

    Returns:
        A list of FillCount
    """
    rows = conn.cursor().execute(
        "SELECT s.strategy, p.holding_type, t.side, COUNT(*) AS fills "
        "FROM v_trades_current t "
        "JOIN positions p ON p.position_id = t.position_id "
        "JOIN strategies s ON s.strategy_id = p.strategy_id "
        "WHERE t.filled_at >= ? AND t.filled_at < ? "
        "GROUP BY s.strategy, p.holding_type, t.side",
        (to_db_time(start), to_db_time(end)),
    ).fetchall()
    return [FillCount(row.strategy, row.holding_type, row.side, row.fills) for row in rows]

def signal_counts(conn, start: datetime, end: datetime) -> list:
    """Return the signals made from start up to (not at) end and not taken, counted per strategy, holding type, side
    and first skip reason ("shadow" for a shadow strategy's)

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware

    Returns:
        A list of SignalCount
    """
    rows = conn.cursor().execute(
        "SELECT s.strategy, g.holding_type, g.side, r.code, COUNT(*) AS signals "
        "FROM signals g "
        "JOIN strategies s ON s.strategy_id = g.strategy_id "
        "JOIN skip_reasons r ON r.skip_reason_id = g.primary_skip_reason_id "
        "WHERE g.taken = 0 AND g.generated_at >= ? AND g.generated_at < ? "
        "GROUP BY s.strategy, g.holding_type, g.side, r.code",
        (to_db_time(start), to_db_time(end)),
    ).fetchall()
    return [SignalCount(row.strategy, row.holding_type, row.side, row.code, row.signals) for row in rows]

def open_position_counts(conn) -> dict:
    """Return how many positions are open now per strategy and holding type

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {(strategy, holding_type): open positions}
    """
    rows = conn.cursor().execute(
        "SELECT strategy, holding_type, COUNT(*) AS positions FROM v_open_positions GROUP BY strategy, holding_type"
    ).fetchall()
    return {(row.strategy, row.holding_type): row.positions for row in rows}

class DayResult(NamedTuple):
    """One strategy's positions closed on one New York date, for one holding type (v_strategy_daily_pnl)"""
    strategy: str
    holding_type: str
    closed: int
    wins: int
    realized_pnl: Decimal

class ShadowResult(NamedTuple):
    """One strategy's shadow buys in a window and their simulated outcomes: wins and losses (a label of 0 is a loss,
    as in v_signal_labels), waiting for a label, taken off the labeler's list, and how each labeled trade ended (a
    label from LABEL_VERSION 1.0.0 has no exit)"""
    strategy: str
    holding_type: str
    buys: int
    wins: int
    losses: int
    waiting: int
    off_list: int
    take_profit: int
    stop_loss: int
    end_of_day: int

def day_results(conn, day: date) -> list:
    """Return each strategy's positions closed on one New York date: how many, how many won and the P/L

    Parameters:
        conn (Connection): An open database connection
        day (date): The New York trading date

    Returns:
        A list of DayResult
    """
    rows = conn.cursor().execute(
        "SELECT strategy, holding_type, positions_closed, winning_positions, realized_pnl "
        "FROM v_strategy_daily_pnl WHERE trade_date_et = ?",
        (day,),
    ).fetchall()
    return [DayResult(row.strategy, row.holding_type, row.positions_closed, row.winning_positions, row.realized_pnl)
            for row in rows]

def day_events(conn, start: datetime, end: datetime, event_types: tuple) -> list:
    """Return the bot_events of the given types from start up to (not at) end, oldest first

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware
        event_types (tuple): The event types to return

    Returns:
        A list of (event_type, details)
    """
    rows = conn.cursor().execute(
        "SELECT event_type, details FROM bot_events "
        f"WHERE occurred_at >= ? AND occurred_at < ? AND event_type IN ({', '.join('?' * len(event_types))}) "
        "ORDER BY bot_event_id",
        (to_db_time(start), to_db_time(end), *event_types),
    ).fetchall()
    return [(row.event_type, row.details) for row in rows]

def rate_limit_low(conn, start: datetime, end: datetime) -> tuple:
    """Return the bot's lowest Alpaca calls left and its most calls in a minute from start up to (not at) end

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware

    Returns:
        (least rate_limit_remaining, most api_calls); each None when no heartbeat read it
    """
    row = conn.cursor().execute(
        "SELECT MIN(rate_limit_remaining) AS least_left, MAX(api_calls) AS most_calls FROM health_status "
        "WHERE process = 'bot' AND recorded_at >= ? AND recorded_at < ?",
        (to_db_time(start), to_db_time(end)),
    ).fetchone()
    return row.least_left, row.most_calls

def data_health_counts(conn, start: datetime, end: datetime) -> dict:
    """Return the data checks saved from start up to (not at) end, counted by status

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware

    Returns:
        {status: checks}
    """
    rows = conn.cursor().execute(
        "SELECT [status], COUNT(*) AS checks FROM data_health WHERE checked_at >= ? AND checked_at < ? "
        "GROUP BY [status]",
        (to_db_time(start), to_db_time(end)),
    ).fetchall()
    return {row.status: row.checks for row in rows}

def shadow_results(conn, start: datetime, end: datetime) -> list:
    """Return the shadow buys made from start up to (not at) end and their simulated outcomes, per strategy and
    holding type

    Parameters:
        conn (Connection): An open database connection
        start (datetime): The window's start, timezone-aware
        end (datetime): The window's end, timezone-aware

    Returns:
        A list of ShadowResult
    """
    rows = conn.cursor().execute(
        "SELECT s.strategy, g.holding_type, COUNT(*) AS buys, "
        "  SUM(CASE WHEN g.label_pnl > 0 THEN 1 ELSE 0 END) AS wins, "
        "  SUM(CASE WHEN g.label_pnl <= 0 THEN 1 ELSE 0 END) AS losses, "
        "  SUM(CASE WHEN g.label_pnl IS NULL AND g.label_status IS NULL THEN 1 ELSE 0 END) AS waiting, "
        "  SUM(CASE WHEN g.label_status IS NOT NULL THEN 1 ELSE 0 END) AS off_list, "
        "  SUM(CASE WHEN g.label_exit = 'take_profit' THEN 1 ELSE 0 END) AS take_profit, "
        "  SUM(CASE WHEN g.label_exit = 'stop_loss' THEN 1 ELSE 0 END) AS stop_loss, "
        "  SUM(CASE WHEN g.label_exit = 'end_of_day' THEN 1 ELSE 0 END) AS end_of_day "
        "FROM signals g "
        "JOIN strategies s ON s.strategy_id = g.strategy_id "
        "JOIN skip_reasons r ON r.skip_reason_id = g.primary_skip_reason_id "
        "WHERE g.side = 'buy' AND r.code = 'shadow' AND g.generated_at >= ? AND g.generated_at < ? "
        "GROUP BY s.strategy, g.holding_type",
        (to_db_time(start), to_db_time(end)),
    ).fetchall()
    return [ShadowResult(row.strategy, row.holding_type, row.buys, row.wins, row.losses, row.waiting, row.off_list,
                         row.take_profit, row.stop_loss, row.end_of_day) for row in rows]
