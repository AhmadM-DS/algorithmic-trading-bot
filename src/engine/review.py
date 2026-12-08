"""
review.py
Review and save this cycle's signals against the risk snapshot: sells first, then buys in the buy order
"""

#Standard Library
from dataclasses import dataclass, field, replace
from datetime import datetime

#Third Party Libraries
import pyodbc

#Local Imports
from engine.candidates import Candidate
from engine.entry import score
from engine.keys import SignalKey
from engine.ordering import BUY_ORDERS, order_buys
from engine.saving import ORDER_WRITE, SignalStamp, save_signal
from logger import ChangeLog, health_log
from order_review import (OrderFactsUnavailable, OrderReview, build_order_facts, log_review, merge_failures,
                          record_price_state, review_order)
from risk import RiskContext, RiskRequest
from storage.connections import is_connection_error, rollback_quietly

ENTRY_MODEL_SKIP = "entry_model"
"""The skip code of a buy the entry model rejected"""

@dataclass(frozen=True)
class Approved:
    """A signal that risk and the pre-order checks approved, ready for its order; signal_id is None only for a
    sell whose signal couldn't be saved (a sell still goes out)"""
    candidate: Candidate
    review: OrderReview
    signal_id: int | None

@dataclass
class ReviewRun:
    """What the review step did: the errors it counted, whether it got as far as building the order facts, how many
    buys the entry model scored and the errors it raised (alerted by the cycle after the sells)"""
    errors: int = 0
    facts_tried: bool = False
    scored: int = 0
    entry_model_errors: list = field(default_factory=list)

def sells_in_order(candidates: list) -> list:
    """Return the sell candidates by strategy, then ticker; never touches the buy order, so a bad setting can't stop a
    sell"""
    return sorted((c for c in candidates if c.signal.side == "sell"), key=lambda c: (c.strategy, c.signal.ticker))

def build_facts(conn, data_client, now: datetime, calendar: dict, tickers: list, profile: dict):
    """Build the order facts; a bug building them is raised as OrderFactsUnavailable (traceback logged), so the
    caller sends the sells through D10's path instead of losing them"""
    try:
        return build_order_facts(conn, data_client, now, calendar, tickers, profile)
    except (OrderFactsUnavailable, pyodbc.Error):
        raise
    except Exception as error:
        health_log.error("Building the order facts failed", exc_info=error)
        raise OrderFactsUnavailable(f"building them failed: {type(error).__name__}: {error}") from error

def _record_prices(conn, facts, watch: ChangeLog, alert, result: "ReviewRun"):
    """Save the latest-price outage state; a failed save is counted, alerted once until it works again, and never
    stops the review (sells above all)"""
    try:
        record_price_state(conn, facts, alert)
    except pyodbc.Error as error:
        if is_connection_error(error):
            raise
        problem = error
    except Exception as error:
        problem = error
    else:
        watch.recovered("price_state", "The latest-price state is recorded again.", alert)
        return
    rollback_quietly(conn, "the latest-price state")
    result.errors += 1
    message = (f"Couldn't record the latest-price state: {type(problem).__name__}: {problem}. Signals are still "
               "reviewed. It's checked again at the next buy signal.")
    if watch.failed("price_state", message, alert):
        health_log.error("Recording the latest-price state failed", exc_info=problem)

class _OrderStepFailed(Exception):
    """The order step (act) raised after the signal was approved and saved: its order may already be at Alpaca"""

def _what_happens(side: str, acted: bool, resend: bool) -> str:
    """Say what becomes of a signal that failed, for its alert"""
    if acted:
        return ("the exit sweep retries it" if side == "sell"
                else "its order may be at Alpaca; the rest of this cycle's buys are blocked")
    return "this sell goes out without the review" if resend else "this one waits for the strategy's next signal"

def review_candidates(conn, data_client, candidates: list, context: RiskContext, *, now: datetime, calendar: dict,
                      profile: dict, stamp: SignalStamp, failed_writes: set, watch: ChangeLog, alert,
                      act=None, result: ReviewRun | None = None, fallback=None, buy_order: str = BUY_ORDERS[0],
                      priority: tuple = (), entry_model=None, warn=None) -> ReviewRun:
    """Review each signal, save it with its decision and price check, and hand each approved one to act

    The order facts are built once, for the buy tickers. Sells go first (by strategy, then ticker), then the buys
    in buy_order, so a bad buy_order can't stop a sell. Each signal is reviewed against the context act returned
    for the one before, so a buy placed this cycle counts as pending for the next. A sell whose signal can't be
    saved still goes out (with no signal_id). A failed signal is rolled back. A bug on one signal is logged,
    counted and alerted once per (strategy, ticker) until it works again (a reviewed sell that works also closes
    that sell's failure without a snapshot), and the others still go through:

    - its order step failed (an order may be at Alpaca): the rest of the cycle's buys are blocked; a sell isn't
      sent again (its positions are with the exit sweep)
    - its review or save failed: a sell goes to fallback (out without the review); a buy waits for the
      strategy's next signal (its candle is done)

    Parameters:
        conn (Connection): The cycle's connection; each save commits
        data_client (StockHistoricalDataClient): For the latest prices
        candidates (list): This cycle's Candidates
        context (RiskContext): This cycle's snapshot
        now (datetime): The cycle's time, timezone-aware
        calendar (dict): Trading days from market_calendar.get_calendar
        profile (dict): The market data profile
        stamp (SignalStamp): What every signal of this cycle is saved with
        failed_writes (set): The cycle's failing saves; updated in place
        watch (ChangeLog): Which (strategy, ticker) reviews are failing
        alert (callable): Sends a critical message
        act (callable | None): act(conn, Approved, context) -> context, e.g. placing the order; None does nothing
        result (ReviewRun | None): Filled in as it goes, so a caller keeps the counts if this raises
        fallback (callable | None): fallback(Candidate, context) -> context sends a sell whose review hit a bug
            and returns the next context (buys blocked if its order couldn't be saved); None drops the sell
        buy_order (str): The rule the buys are reviewed in, one of BUY_ORDERS (checked at startup)
        priority (tuple): STRATEGY_PRIORITY, strategy names highest first
        entry_model (object | None): The entry model built at startup; each buy is scored just before its own review,
            after every sell was sent, so the model never delays a sell. None scores nothing
        warn (callable | None): Sends a health message: the latest-price state, which only drops buys (6.5b D3);
            None sends it with alert

    Returns:
        The ReviewRun

    Raises:
        OrderFactsUnavailable if the facts can't be built; pyodbc.Error if the connection is lost
    """
    result = ReviewRun() if result is None else result
    buys = [c for c in candidates if c.signal.side == "buy"]
    result.facts_tried = True
    facts = build_facts(conn, data_client, now, calendar, sorted({c.signal.ticker for c in buys}), profile)
    _record_prices(conn, facts, watch, alert if warn is None else warn, result)

    def attempt(candidate: Candidate, context: RiskContext) -> RiskContext:
        signal = candidate.signal
        key = SignalKey("review", candidate.strategy, signal.ticker)
        try:
            context = _one(conn, candidate, context, facts, stamp, failed_writes, alert, act)
        except _OrderStepFailed as failure:
            problem, acted = failure.__cause__, True
        except pyodbc.Error as error:
            if is_connection_error(error):
                raise
            problem, acted = error, False
        except Exception as error:
            problem, acted = error, False
        else:
            message = f"{candidate.strategy} {signal.ticker} signals are reviewed again."
            kinds = ("review", "sell") if signal.side == "sell" else ("review",)
            for kind in kinds:
                watch.recovered(SignalKey(kind, candidate.strategy, signal.ticker), message, alert)
            return context
        rollback_quietly(conn, f"the review of {candidate.strategy} {signal.ticker}")
        result.errors += 1
        resend = signal.side == "sell" and not acted and fallback is not None
        message = (f"Couldn't review {candidate.strategy} {signal.side} {signal.ticker}: "
                   f"{type(problem).__name__}: {problem}. The other signals still go through; "
                   f"{_what_happens(signal.side, acted, resend)}.")
        if watch.failed(key, message, alert):
            health_log.error(f"Review of {candidate.strategy} {signal.ticker} failed", exc_info=problem)
        if acted:
            return context.with_failed_write(ORDER_WRITE)
        return fallback(candidate, context) if resend else context

    for candidate in sells_in_order(candidates):
        context = attempt(candidate, context)
    for candidate in order_buys(buys, buy_order, list(priority)):
        context = attempt(score(candidate, entry_model, result), context)
    return result

def _one(conn, candidate: Candidate, context: RiskContext, facts, stamp: SignalStamp, failed_writes: set, alert,
         act) -> RiskContext:
    """Review, save and (if approved) act on one signal (a buy already scored by the entry model); return the
    context for the next one

    Raises:
        _OrderStepFailed if act raised (a lost connection is raised as it is, so the cycle ends)
    """
    signal = candidate.signal
    request = RiskRequest(signal=signal, strategy_id=candidate.strategy_id, price=signal.entry_price)
    review = review_order(request, context, facts)
    if candidate.verdict is not None and not candidate.verdict.passed:
        review = replace(review, decision=merge_failures(review.decision, [ENTRY_MODEL_SKIP]))
    signal_id = save_signal(conn, candidate, review, context, stamp=stamp, failed_writes=failed_writes)
    if signal_id is None and signal.side == "buy":
        return context
    log_review(request, review, facts, candidate.strategy, alert)
    if review.decision.approved_quantity == 0 or act is None:
        return context
    try:
        return act(conn, Approved(candidate, review, signal_id), context)
    except Exception as error:
        if isinstance(error, pyodbc.Error) and is_connection_error(error):
            raise
        raise _OrderStepFailed(str(error)) from error
