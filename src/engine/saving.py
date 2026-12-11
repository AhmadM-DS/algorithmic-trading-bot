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
from storage.signals import insert_signal, insert_signal_features

ORDER_WRITE = "orders"
"""The failed_writes name of an order row the bot couldn't save while the database still matched Alpaca (no order
sent; any cancels already saved)"""
ANSWER_WRITE = "order_answers"
"""The failed_writes name of what Alpaca answered that couldn't be saved after something was done there; only a full
order save or a restart clears it, never the orders probe"""
ORDER_SAVES = (ORDER_WRITE, ANSWER_WRITE)
"""Both order save names: an order saved in full clears them"""

class FailedWrites(set):
    """The names of the bot's own saves that are failing; a name added this cycle isn't cleared until the next"""

    def __init__(self, names=()):
        super().__init__(names)
        self._this_cycle = set()

    def new_cycle(self):
        """Start a cycle: names added before it can be cleared again"""
        self._this_cycle.clear()

    def added_this_cycle(self, name) -> bool:
        """Check whether name was added since the cycle began

        Parameters:
            name (str): A save's name

        Returns:
            True if it was
        """
        return name in self._this_cycle

    def add(self, name):
        """Add a failing save, remembered as added this cycle

        Parameters:
            name (str): The save's name
        """
        super().add(name)
        self._this_cycle.add(name)

    def update(self, *others):
        """Add every name in others, each remembered as added this cycle

        Parameters:
            *others (iterable): Groups of save names
        """
        for names in others:
            for name in names:
                self.add(name)

    def discard(self, name):
        """Clear a save unless it was added this cycle

        Parameters:
            name (str): The save's name
        """
        if name not in self._this_cycle:
            super().discard(name)

    def difference_update(self, *others):
        """Clear every name in others except those added this cycle

        Parameters:
            *others (iterable): Groups of save names
        """
        super().difference_update(*(set(names) - self._this_cycle for names in others))

    def remove(self, name):
        """Clear a save unless it was added this cycle

        Parameters:
            name (str): The save's name

        Raises:
            KeyError if name isn't failing
        """
        if name not in self:
            raise KeyError(name)
        self.discard(name)

    def pop(self):
        """Clear and return one save that wasn't added this cycle

        Returns:
            The save's name

        Raises:
            KeyError if every name was added this cycle
        """
        for name in self:
            if name not in self._this_cycle:
                super().discard(name)
                return name
        raise KeyError("pop from FailedWrites with no name it may clear")

    def clear(self):
        """Clear every save not added this cycle"""
        self.difference_update(set(self))

    def intersection_update(self, *others):
        """Keep only names in every one of others, and those added this cycle

        Parameters:
            *others (iterable): Groups of save names
        """
        self.difference_update(set(self) - set(self).intersection(*others))

    def symmetric_difference_update(self, other):
        """Clear names in other (unless added this cycle) and add the rest of other

        Parameters:
            other (iterable): Names to toggle
        """
        other = set(other)
        leaving, joining = other & self, other - self
        self.difference_update(leaving)
        self.update(joining)

    def __ior__(self, other):
        self.update(other)
        return self

    def __isub__(self, other):
        self.difference_update(other)
        return self

    def __iand__(self, other):
        self.intersection_update(other)
        return self

    def __ixor__(self, other):
        self.symmetric_difference_update(other)
        return self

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
    """Save a reviewed signal, its features, its risk decision and (for a buy) its price check, then commit once

    A data or permission error rolls the whole save back, adds the failing step's name to failed_writes and returns
    None, so no order goes out. A save that works removes the names of the steps that wrote a row.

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
        pyodbc.Error if the connection is lost; any other error from a bug. Both roll back first and leave
        failed_writes as it was
    """
    def work(step) -> int:
        signal_id = _insert(conn, candidate, review.decision.approved_quantity,
                            review.decision.failed_checks, stamp, step)
        step("risk_decisions")
        request = RiskRequest(signal=candidate.signal, strategy_id=candidate.strategy_id, price=review.price)
        save_risk_decision(conn, signal_id, request, review.decision, context)
        step.wrote()
        step("order_reviews")
        if save_order_review(conn, signal_id, review):
            step.wrote()
        return signal_id

    return _transaction(conn, candidate, failed_writes, work)

def save_unreviewed_sell(conn, candidate: Candidate, *, quantity: int, skip_reasons: tuple, stamp: SignalStamp,
                         failed_writes: set) -> int | None:
    """Save a sell decided without a risk snapshot: the signal and its features, no risk decision or order review

    Failures are handled as in save_signal, under the names "signals" and "signal_features".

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
    def work(step) -> int:
        return _insert(conn, candidate, quantity, skip_reasons, stamp, step)

    return _transaction(conn, candidate, failed_writes, work)

def _insert(conn, candidate: Candidate, quantity: int, skip_reasons: tuple, stamp: SignalStamp, step) -> int:
    """Insert the signal row and its features and return the signal_id; the caller commits"""
    signal, verdict = candidate.signal, candidate.verdict
    signal_id = insert_signal(
        conn, side=signal.side, time_frame=signal.time_frame, holding_type=signal.holding_type, ticker=signal.ticker,
        strategy_id=candidate.strategy_id, quantity=quantity, stop_price=signal.stop_price,
        target_price=signal.target_price, reason=signal.reason, strategy_version=signal.strategy_version,
        generated_at=stamp.generated_at, source=stamp.source, git_commit=stamp.git_commit,
        market_data_plan=stamp.market_data_plan, data_feed=stamp.data_feed, skip_reasons=skip_reasons,
        feature_version=candidate.features.version, model_version=verdict.model_version if verdict else None,
        probability=verdict.probability if verdict else None)
    step.wrote()
    step("signal_features")
    if insert_signal_features(conn, signal_id, candidate.features.values):
        step.wrote()
    return signal_id

class _Step:
    """The save step running now, by its failed_writes name, and the steps that wrote a row"""

    def __init__(self):
        self.name = "signals"
        self.written = set()

    def __call__(self, name: str):
        self.name = name

    def wrote(self):
        """Record that the step running now wrote a row"""
        self.written.add(self.name)

def _transaction(conn, candidate: Candidate, failed_writes: set, work) -> int | None:
    """Run work(step), which names each write it makes and returns the signal_id, and commit"""
    step, saved = _Step(), False
    try:
        signal_id = work(step)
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
    failed_writes.difference_update(step.written)
    return signal_id
