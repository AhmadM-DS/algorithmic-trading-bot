"""
orders.py
Send approved signals to Alpaca: buys through place_order with the decision's quantity, sells through
close_position; and the sells that go out while there's no risk snapshot (D10)
"""

#Standard Library
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

#Third Party Libraries
import pyodbc

#Local Imports
from config.constants import TIME_IN_FORCE
from data import NEW_YORK, is_market_open
from engine.candidates import Candidate
from engine.review import Approved
from engine.saving import ANSWER_WRITE, ORDER_SAVES, ORDER_WRITE, SignalStamp, save_unreviewed_sell
from execution import AnswerNotSaved, OrderRequest, place_order
from exits import ExitWatch, ShareBook, close_position
from logger import ChangeLog, db_log, trades_log
from order_review import alert_closed_sell, merge_failures
from risk import RiskContext, decide_sell
from storage.connections import CONNECT_ERRORS, is_connection_error, rollback_quietly
from storage.exits import get_positions_by_holding_type
from storage.orders import insert_probe_order
from storage.watchlist import get_or_create_ticker

def _naive_utc(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def held_positions(conn, strategy_id: int, ticker: str) -> list:
    """Return this strategy's open positions in a ticker, oldest first (every holding type)"""
    return [position for position in get_positions_by_holding_type(conn, list(TIME_IN_FORCE))
            if position["strategy_id"] == strategy_id and position["ticker"] == ticker]

def _close_quietly(conn):
    """Close the probe's connection; one that's already gone can't be, and that's logged (the server rolled it
    back)"""
    try:
        conn.close()
    except pyodbc.Error as error:
        db_log.warning(f"Couldn't close the orders probe's connection: {error}")

def probe_orders(connect, failed_writes: set, now: datetime, watch: ChangeLog, *, cycle_conn, seconds: int):
    """Clear "orders" from failed_writes once an order row can be inserted again (ORD-PROBE); the cycle runs it last,
    only when "orders" was failing as the cycle began (so DB-20 alerts every outage), and the clear counts from the
    next cycle

    Runs only while "orders" is failing (otherwise the watch forgets it, without a line). On its own connection,
    whose queries wait at most seconds, it inserts one probe order row and always rolls it back and closes, never
    committing. It never clears "order_answers" (a save after the send): only an order saved in full does. A
    connection or database error, a lost connection included, leaves "orders" failing and is never raised; so does
    a connect that hands back the cycle's own connection, which is left untouched, or one with autocommit on, which
    is closed without inserting.

    Parameters:
        connect (callable): Opens a new database connection
        failed_writes (set): The cycle's failing saves; updated in place
        now (datetime): The cycle's time, timezone-aware
        watch (ChangeLog): Logs the probe failing and working again, once each
        cycle_conn (Connection): The cycle's own connection, never used by the probe
        seconds (int): ORDERS_PROBE_SECONDS, the probe's query timeout
    """
    if ORDER_WRITE not in failed_writes:
        watch.forget(ORDER_WRITE)
        return
    try:
        conn = connect()
    except CONNECT_ERRORS as error:
        watch.failed(ORDER_WRITE,
                     f"Orders probe couldn't connect; buys stay blocked: {type(error).__name__}: {error}")
        return
    if conn is cycle_conn:
        watch.failed(ORDER_WRITE, "Orders probe was handed the cycle's own connection, so it didn't run; buys stay "
                                  "blocked")
        return
    try:
        if conn.autocommit:
            watch.failed(ORDER_WRITE, "Orders probe's connection has autocommit on, so it didn't insert (the row "
                                      "would be committed); buys stay blocked")
            return
        conn.timeout = seconds
        if insert_probe_order(conn, _naive_utc(now), next(iter(TIME_IN_FORCE.values()))) is None:
            watch.failed(ORDER_WRITE, "Orders probe has no strategies or tickers row to borrow; buys stay blocked "
                                      "until a real order saves")
            return
    except pyodbc.Error as error:
        watch.failed(ORDER_WRITE, f"Orders probe couldn't save its row; buys stay blocked: {error}")
        return
    finally:
        rollback_quietly(conn, "the orders probe")
        _close_quietly(conn)
    watch.recovered(ORDER_WRITE, "Orders probe inserted an order row (rolled back); `orders` no longer blocks buys "
                                 "from the next cycle.")
    failed_writes.discard(ORDER_WRITE)

def _guarded(conn, failed_writes: set, what: str, action):
    """Run an order save; a data error is a failed save (rolled back, logged, None returned): "order_answers" when
    it came after the send (AnswerNotSaved), else "orders"; a lost connection is raised
    """
    try:
        result = action()
    except pyodbc.Error as error:
        if is_connection_error(error):
            raise
        rollback_quietly(conn, "an order save")
        if isinstance(error, AnswerNotSaved):
            failed_writes.add(ANSWER_WRITE)
            db_log.error(f"Couldn't save Alpaca's answer for {what} (it may be at Alpaca); buys are blocked until an "
                         f"order saves in full again: {error}")
        else:
            failed_writes.add(ORDER_WRITE)
            db_log.error(f"Couldn't save the order for {what}; buys are blocked until an order saves again: {error}")
        return None
    return result

def saved_in_full(failed_writes: set):
    """Clear both order save names: an order and Alpaca's answer were saved"""
    failed_writes.difference_update(ORDER_SAVES)

def _close_positions(conn, candidate: Candidate, signal_id: int | None, price, *, broker, book: ShareBook,
                     now: datetime, exit_watch: ExitWatch, failed_writes: set) -> bool:
    """Close every open position of the signal's strategy in its ticker through close_position, from the cycle's
    one share count, each sell carrying signal_id. A sell with no price is saved at the position's entry price,
    as exits are.

    close_position starts each close in the exit watch, and leaves a position untouched for the next sweep when
    the ticker's count can't be used (spent, or no count). A close that fails (a failed order save, or a bug) is
    rolled back and handed to the sweep, and the other positions still close (if its sell may be out, the book
    has its ticker spent, so they're left for the sweep too); a bug is raised once the others were handled (a lost
    connection at once).

    Returns:
        True if an order save failed (the caller blocks the rest of the cycle's buys)
    """
    signal, request_price = candidate.signal, None if price is None else Decimal(str(price))
    failed, problem = False, None
    for position in held_positions(conn, candidate.strategy_id, signal.ticker):
        position_id = position["position_id"]
        try:
            result = _guarded(conn, failed_writes, f"{candidate.strategy} sell {signal.ticker}",
                              lambda: close_position(position, "signal", conn, broker, book=book,
                                                     price=request_price, now=_naive_utc(now), watch=exit_watch,
                                                     signal_id=signal_id))
        except Exception as error:
            if isinstance(error, pyodbc.Error) and is_connection_error(error):
                raise
            rollback_quietly(conn, f"the close of position {position_id}")
            exit_watch.start(position_id, "signal", _naive_utc(now), signal_id)
            problem = problem or error
            continue
        if result is None:
            exit_watch.start(position_id, "signal", _naive_utc(now), signal_id)
            failed = True
        elif result.order is not None and result.order.order_id is not None:
            saved_in_full(failed_writes)
    if problem is not None:
        raise problem
    return failed

def make_act(*, broker, book: ShareBook, now: datetime, exit_watch: ExitWatch, failed_writes: set):
    """Return the act review_candidates calls for each approved signal: send it, and return the next context

    A buy goes through place_order at the review's price with the decision's quantity and the signal's stop and
    target; unless Alpaca rejected it or it was skipped, it counts as pending for the next signal. A sell closes
    the strategy's positions in the ticker through close_position (exit_reason "signal"). If an order couldn't be
    saved (it may already be at Alpaca), the context returned blocks the rest of this cycle's buys.
    """
    def act(conn, approved: Approved, context: RiskContext) -> RiskContext:
        candidate, review = approved.candidate, approved.review
        signal, quantity = candidate.signal, review.decision.approved_quantity
        if signal.side == "sell":
            failed = _close_positions(conn, candidate, approved.signal_id, review.price, broker=broker, book=book,
                                      now=now, exit_watch=exit_watch, failed_writes=failed_writes)
            return context.with_failed_write(ORDER_WRITE) if failed else context

        def buy():
            ticker_id = get_or_create_ticker(conn, signal.ticker, now.astimezone(ZoneInfo(NEW_YORK)).date())
            request = OrderRequest(strategy=candidate.strategy, strategy_id=candidate.strategy_id,
                                   ticker=signal.ticker, ticker_id=ticker_id, side="buy", quantity=quantity,
                                   holding_type=signal.holding_type, price=Decimal(str(review.price)),
                                   stop_price=Decimal(str(signal.stop_price)),
                                   target_price=Decimal(str(signal.target_price)), signal_id=approved.signal_id)
            return place_order(request, conn, broker, now=_naive_utc(now))

        result = _guarded(conn, failed_writes, f"{candidate.strategy} buy {signal.ticker}", buy)
        if result is None:
            return context.with_failed_write(ORDER_WRITE)
        if result.status == "skipped":
            return context
        saved_in_full(failed_writes)
        if result.status == "rejected":
            return context
        return context.with_pending_buy(candidate.strategy_id, signal.ticker, quantity, review.price)
    return act

def sell_without_snapshot(conn, candidate: Candidate, *, mode: str | None, broker, book: ShareBook, now: datetime,
                          calendar: dict, stamp: SignalStamp, exit_watch: ExitWatch, failed_writes: set,
                          alert) -> bool:
    """Save and send a sell while there's no risk snapshot (D10), so a sell is never blocked by it

    Decided by the same rules as a reviewed sell: risk's sell rule (decide_sell: a shadow strategy never sells,
    else the smaller of what the database and the cycle's Alpaca count hold) and the market-open check, merged in
    the same priority order, and alerted the same way when the market is closed. Alpaca isn't asked when the sell
    can't go out anyway (shadow, or market closed). Saved with no risk decision or order review; nothing skipped
    is sent. With no usable count (none from Alpaca, or the ticker spent this cycle) nothing could decide it, so
    it's neither saved nor sent: its positions go to the exit sweep (exit_reason "signal"), which sells them from
    a fresh count, so a strategy that signals only once doesn't lose its sell.

    A sell whose signal can't be saved still goes out, with no signal_id on its order.

    Returns:
        True if an order save failed (a reviewed cycle then blocks the rest of its buys)
    """
    signal = candidate.signal
    positions = held_positions(conn, candidate.strategy_id, signal.ticker)
    if not positions:
        trades_log.debug(f"{candidate.strategy} sell of {signal.ticker} dropped: it holds none now")
        return False
    held, open_now = sum(position["shares_held"] for position in positions), is_market_open(calendar, now)
    broker_shares = book.available(signal.ticker) if mode != "shadow" and open_now else held
    if broker_shares is None:
        for position in positions:
            exit_watch.start(position["position_id"], "signal", _naive_utc(now))
        trades_log.warning(f"{candidate.strategy} sell of {signal.ticker} not saved or sent: no risk snapshot and "
                           "no usable share count this cycle; the exit sweep sells it from a fresh count")
        return False
    decision = merge_failures(decide_sell(mode, held, broker_shares), [] if open_now else ["market_closed"])
    signal_id = save_unreviewed_sell(conn, candidate, quantity=decision.approved_quantity,
                                     skip_reasons=decision.failed_checks, stamp=stamp, failed_writes=failed_writes)
    if decision.approved_quantity == 0:
        trades_log.warning(f"{candidate.strategy} sell of {signal.ticker} skipped ({decision.skip_reason}); no risk "
                           "snapshot this cycle")
        if "market_closed" in decision.failed_checks:
            alert_closed_sell(signal.ticker, candidate.strategy, alert)
        return False
    trades_log.info(f"{candidate.strategy} sell of {signal.ticker} sent without a risk snapshot: "
                    f"{decision.approved_quantity} shares")
    return _close_positions(conn, candidate, signal_id, signal.entry_price, broker=broker, book=book, now=now,
                            exit_watch=exit_watch, failed_writes=failed_writes)
