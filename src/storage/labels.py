"""
storage/labels.py
Read the shadow buys still waiting for a label, and save the label the shadow labeler worked out or why there's none
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

#Local Imports
from logger import db_log

SKIPPED = "skipped"
GIVEN_UP = "given_up"
"""The label_status values: a shadow buy that can't be simulated, and one with no label within LABEL_RETRY_DAYS"""

@dataclass(frozen=True)
class ShadowBuy:
    """A live shadow buy waiting for its label, with what the walk needs; sized_quantity is None when no risk
    decision was saved"""
    signal_id: int
    strategy_id: int
    strategy: str
    ticker: str
    holding_type: str
    generated_at: datetime
    stop_price: float | None
    target_price: float | None
    sized_quantity: int | None

def get_unlabeled_shadow_buys(conn) -> list:
    """Return every live shadow buy with no label and no label_status, oldest first

    A shadow buy is a buy whose primary skip reason is "shadow" (a shadow strategy's buy that the entry model also
    rejected still counts).

    Parameters:
        conn (Connection): An open database connection

    Returns:
        A list of ShadowBuy, generated_at in UTC (aware)
    """
    rows = conn.execute(
        "SELECT s.signal_id, s.strategy_id, st.strategy, t.ticker, s.holding_type, s.generated_at, s.stop_price, "
        "s.target_price, d.sized_quantity "
        "FROM signals s "
        "JOIN strategies st ON st.strategy_id = s.strategy_id "
        "JOIN tickers t ON t.ticker_id = s.ticker_id "
        "JOIN skip_reasons r ON r.skip_reason_id = s.primary_skip_reason_id "
        "LEFT JOIN risk_decisions d ON d.signal_id = s.signal_id "
        "WHERE s.side = 'buy' AND r.code = 'shadow' AND s.[source] = 'live' AND s.label_pnl IS NULL "
        "AND s.label_status IS NULL "
        "ORDER BY s.generated_at, s.signal_id").fetchall()
    return [ShadowBuy(signal_id=row.signal_id, strategy_id=row.strategy_id, strategy=row.strategy, ticker=row.ticker,
                      holding_type=row.holding_type, generated_at=row.generated_at.replace(tzinfo=timezone.utc),
                      stop_price=None if row.stop_price is None else float(row.stop_price),
                      target_price=None if row.target_price is None else float(row.target_price),
                      sized_quantity=row.sized_quantity) for row in rows]

def save_label(conn, signal_id: int, label_pnl: Decimal, label_exit: str, label_version: str) -> bool:
    """Save a simulated label on a signal that has none; a label is written once and never changed

    Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        signal_id (int): The shadow buy
        label_pnl (Decimal): Its simulated P/L after costs, four places
        label_exit (str): How the simulated trade ended: "stop_loss", "take_profit" or "end_of_day"
        label_version (str): The labeler's LABEL_VERSION

    Returns:
        True if the label was saved, False if the signal already had a label or a label_status
    """
    return _update(conn, "label_pnl = ?, label_exit = ?, label_source = 'simulated', label_version = ?",
                   (label_pnl, label_exit, label_version), signal_id)

def save_label_status(conn, signal_id: int, status: str) -> bool:
    """Take a shadow buy off the labeler's list for good: SKIPPED or GIVEN_UP

    Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        signal_id (int): The shadow buy
        status (str): SKIPPED or GIVEN_UP

    Returns:
        True if the status was saved, False if the signal already had a label or a label_status
    """
    return _update(conn, "label_status = ?", (status,), signal_id)

def _update(conn, assignments: str, values: tuple, signal_id: int) -> bool:
    """Set the label columns of a signal that has no label and no label_status yet; return whether it did"""
    cursor = conn.cursor()
    cursor.execute(f"UPDATE signals SET {assignments} WHERE signal_id = ? AND label_pnl IS NULL "
                   "AND label_status IS NULL", (*values, signal_id))
    db_log.debug(f"signals label columns saved: signal_id {signal_id} ({cursor.rowcount} row)")
    return cursor.rowcount == 1
