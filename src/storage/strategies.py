"""
strategies.py
Read and write the strategies table
"""

#Third Party Libraries
from pyodbc import IntegrityError

#Local Imports
from logger import db_log
from storage.connections import is_duplicate_error
from storage.orders import DONE_STATUSES

SEEDED_STRATEGIES = ("manual", "unknown")
"""Rows the schema seeds for trades the bot didn't place; off, never with a class"""

def register_strategy(conn, name: str, time_frame: str, holding_type: str) -> bool:
    """Insert a new strategy in shadow mode with no budget

    Parameters:
        conn (Connection): An open database connection
        name (str): The strategy's NAME
        time_frame (str): The strategy's TIME_FRAME, e.g. "15Min"
        holding_type (str): The strategy's DEFAULT_HOLDING_TYPE, "day" or "swing"

    Returns:
        True if inserted, False if the name was already registered

    Raises:
        pyodbc.IntegrityError for any database error other than a duplicate
    """
    try:
        conn.cursor().execute(
            "INSERT INTO strategies (strategy, time_frame, default_holding_type, budget, mode) "
            "VALUES (?, ?, ?, 0, 'shadow')",
            (name, time_frame, holding_type),
        )
    except IntegrityError as e:
        if is_duplicate_error(e):
            db_log.info(f"Strategy {name} is already registered")
            return False
        raise
    db_log.info(f"Registered strategy {name} ({time_frame}, {holding_type}): shadow, budget 0")
    return True

def get_strategy_rows(conn) -> dict:
    """Return every strategies row, in any mode, by name

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {name: {"strategy_id", "time_frame", "default_holding_type", "budget", "mode"}}
    """
    cursor = conn.cursor()
    cursor.execute("SELECT strategy_id, strategy, time_frame, default_holding_type, budget, mode "
                   "FROM strategies")
    return {row.strategy: {"strategy_id": row.strategy_id, "time_frame": row.time_frame,
                           "default_holding_type": row.default_holding_type, "budget": row.budget,
                           "mode": row.mode}
            for row in cursor.fetchall()}

def get_active_strategies(conn) -> list:
    """Return the strategies the cycle runs: shadow and live, and off ones while they hold open positions

    Shadow and live make new signals every cycle; an off one runs only so its held positions still get their sells
    (STR-10); mode tells the caller what to do with them. Called every cycle, so changing a strategy's mode needs no
    restart.

    Parameters:
        conn (Connection): An open database connection

    Returns:
        A list of {"strategy_id", "strategy", "time_frame", "default_holding_type", "budget", "mode"},
        ordered by name
    """
    cursor = conn.cursor()
    cursor.execute("SELECT strategy_id, strategy, time_frame, default_holding_type, budget, mode "
                   "FROM strategies s WHERE mode IN ('shadow', 'live') OR (mode = 'off' AND EXISTS "
                   "(SELECT 1 FROM v_open_positions p WHERE p.strategy_id = s.strategy_id)) ORDER BY strategy")
    return [{"strategy_id": row.strategy_id, "strategy": row.strategy, "time_frame": row.time_frame,
             "default_holding_type": row.default_holding_type, "budget": row.budget, "mode": row.mode}
            for row in cursor.fetchall()]

def count_open_positions(conn, strategy_id: int) -> int:
    """Return how many open positions a strategy holds

    Parameters:
        conn (Connection): An open database connection
        strategy_id (int): The strategy's id

    Returns:
        The number of open positions as an int
    """
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM v_open_positions WHERE strategy_id = ?", (strategy_id,))
    return cursor.fetchone()[0]

def count_working_buys(conn, strategy_id: int) -> int:
    """Return how many of a strategy's buy orders aren't done yet (they may still fill and open a position)

    Parameters:
        conn (Connection): An open database connection
        strategy_id (int): The strategy's id

    Returns:
        The number of buys not filled, canceled, expired, rejected, replaced or never sent, as an int
    """
    done = ", ".join("?" * len(DONE_STATUSES))
    cursor = conn.cursor()
    cursor.execute(f"SELECT COUNT(order_id) FROM orders WHERE strategy_id = ? AND side = 'buy' "
                   f"AND parent_order_id IS NULL AND [status] NOT IN ({done})", (strategy_id, *DONE_STATUSES))
    return cursor.fetchone()[0]
