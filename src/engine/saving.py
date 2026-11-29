"""
saving.py
Save one reviewed signal with its risk decision and order review in one transaction
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime

#Third Party Libraries
import pyodbc

#Local Imports
from engine.candidates import Candidate
from logger import db_log
from order_review import OrderReview, save_order_review
from risk import RiskContext, RiskRequest, save_risk_decision
from storage.connections import is_connection_error, rollback_quietly
from storage.signals import insert_signal

ORDER_WRITE = "orders"
"""The failed_writes name of an order row the bot couldn't save"""

@dataclass(frozen=True)
class SignalStamp:
    """What every signal of one cycle is saved with: when, which code, which data"""
    generated_at: datetime
    git_commit: str
    market_data_plan: str
    data_feed: str
    source: str = "live"


def save_signal(conn, candidate: Candidate, review: OrderReview, context: RiskContext, *, stamp: SignalStamp,
                failed_writes: set) -> int | None:
    """Save a reviewed signal, its risk decision and (for a buy) its price check, then commit once

    A data or permission error rolls the whole save back, adds the failing step's name ("signals",
    "risk_decisions", "order_reviews"; a failed commit counts as "signals") to failed_writes and returns None, so
    no order goes out. A save that works removes the names of the steps it ran; a sell runs no order review, so
    it can't clear "order_reviews".

    Parameters:
        conn (Connection): An open database connection; this function commits
        candidate (Candidate): The signal and its strategy
        review (OrderReview): What review_order answered
        context (RiskContext): The snapshot it was decided from
        stamp (SignalStamp): This cycle's time, commit and data plan
        failed_writes (set): The cycle's failing saves; updated in place

    Returns:
        The new signal_id, or None if the save failed

    Raises:
        pyodbc.Error if the connection is lost (the cycle ends, D8); any other error from a bug. Both roll back
        first and leave failed_writes as it was
    """
    def work(step) -> tuple:
        signal_id = _insert(conn, candidate, review.decision.approved_quantity, review.decision.failed_checks, stamp)
        step("risk_decisions")
        request = RiskRequest(signal=candidate.signal, strategy_id=candidate.strategy_id, price=review.price)
        save_risk_decision(conn, signal_id, request, review.decision, context)
        step("order_reviews")
        reviewed = save_order_review(conn, signal_id, review)
        return signal_id, {"signals", "risk_decisions"} | ({"order_reviews"} if reviewed else set())

    return _transaction(conn, candidate, failed_writes, work)

def save_unreviewed_sell(conn, candidate: Candidate, *, quantity: int, skip_reasons: tuple, stamp: SignalStamp,
                         failed_writes: set) -> int | None:
    """Save a sell decided without a risk snapshot (D10): the signal only, no risk decision or order review

    Failures are handled as in save_signal, under the name "signals".

    Parameters:
        conn (Connection): An open database connection; this function commits
        candidate (Candidate): The sell and its strategy
        quantity (int): The shares held (0 when skipped)
        skip_reasons (tuple): () when it's sent, ("market_closed",) when it can't be
        stamp (SignalStamp): This cycle's time, commit and data plan
        failed_writes (set): The cycle's failing saves; updated in place

    Returns:
        The new signal_id, or None if the save failed
    """
    def work(step) -> tuple:
        return _insert(conn, candidate, quantity, skip_reasons, stamp), {"signals"}

    return _transaction(conn, candidate, failed_writes, work)

def _insert(conn, candidate: Candidate, quantity: int, skip_reasons: tuple, stamp: SignalStamp) -> int:
    """Insert the signal row; the caller commits"""
    signal = candidate.signal
    return insert_signal(
        conn, side=signal.side, time_frame=signal.time_frame, holding_type=signal.holding_type, ticker=signal.ticker,
        strategy_id=candidate.strategy_id, quantity=quantity, stop_price=signal.stop_price,
        target_price=signal.target_price, reason=signal.reason, strategy_version=signal.strategy_version,
        generated_at=stamp.generated_at, source=stamp.source, git_commit=stamp.git_commit,
        market_data_plan=stamp.market_data_plan, data_feed=stamp.data_feed, skip_reasons=skip_reasons)

class _Step:
    """The save step running now, by its failed_writes name; calling it names the next step"""

    def __init__(self):
        self.name = "signals"

    def __call__(self, name: str):
        self.name = name

def _transaction(conn, candidate: Candidate, failed_writes: set, work) -> int | None:
    """Run work(step) and commit, with save_signal's failure rules

    work names each write with step(name) before making it and returns (signal_id, names of the writes it made).
    """
    step, saved = _Step(), False
    try:
        signal_id, written = work(step)
        step("signals")
        conn.commit()
        saved = True
    except pyodbc.Error as error:
        if is_connection_error(error):
            raise
        failed_writes.add(step.name)
        signal = candidate.signal
        db_log.error(f"Couldn't save {step.name} for {candidate.strategy} {signal.side} {signal.ticker}; buys are "
                     f"blocked until it saves again: {error}")
        return None
    finally:
        if not saved:
            rollback_quietly(conn, "a signal save")
    failed_writes.difference_update(written)
    return signal_id
