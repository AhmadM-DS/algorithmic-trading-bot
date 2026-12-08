"""
sweep.py
Once per cycle: close day positions near the close, leftovers from an earlier day and closes that haven't finished
"""

#Standard Library
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

#Third Party Libraries
import pyodbc

#Local Imports
from config.constants import CLOSING_ALERT_MINUTES, END_OF_DAY_CLOSE_MINUTES
from data.market_calendar import is_market_open, session_times
from execution.broker import BrokerUnavailable, OrderRejected
from exits.close import ExitResult, close_position
from exits.shares import ShareBook
from logger import trades_log
from notifications import send, send_critical
from storage.connections import is_connection_error, rollback_quietly
from storage.exits import (get_closing_positions, get_open_buys, get_open_position, get_position_orders,
                           get_positions_by_holding_type)
from storage.orders import DONE_STATUSES

DONE_TRYING = ("sent", "nothing_to_sell")
WENT_THROUGH = (*DONE_TRYING, "rejected", "unknown")
"""Results of a close that ran all the way to Alpaca: only these end a failing close's alert"""

@dataclass(frozen=True)
class ExitReport:
    """What one sweep did

    status: "done", "market_closed" (nothing runs outside regular hours) or "database_down" (no positions read, so
    nothing was sold). lost_connection says the connection itself was gone, reading positions or at the last result's
    close (the sweep stopped there). Each position's outcome is in results; the share count lives in the cycle's
    ShareBook.
    """
    status: str
    results: tuple = ()
    cancelled_buys: tuple = ()
    lost_connection: bool = False

def close_time(session_close: datetime, holding_type: str) -> datetime | None:
    """Return when a holding type's end-of-day close starts: END_OF_DAY_CLOSE_MINUTES before that day's close

    Parameters:
        session_close (datetime): Today's close from the trading calendar (early closes included)
        holding_type (str): e.g. "day"

    Returns:
        The start time, or None for a holding type that's never closed at the end of the day (swing)
    """
    minutes = END_OF_DAY_CLOSE_MINUTES.get(holding_type)
    return None if minutes is None else session_close - timedelta(minutes=minutes)

def _naive_utc(moment: datetime) -> datetime:
    """Return a timezone-aware time as naive UTC, as the database stores it"""
    return moment.astimezone(timezone.utc).replace(tzinfo=None)

def _positions_to_close(conn, watch, due_types: list, session_open: datetime) -> list:
    """Return [(position, exit_reason, is_leftover)] in order: earlier-day leftovers, due day positions, the rest"""
    plan, seen = [], set()

    def add(position, exit_reason, leftover=False):
        if position["position_id"] not in seen:
            seen.add(position["position_id"])
            plan.append((position, watch.reason(position["position_id"]) or exit_reason, leftover))

    end_of_day = get_positions_by_holding_type(conn, list(END_OF_DAY_CLOSE_MINUTES))
    for position in end_of_day:
        if position["opened_at"] < session_open:
            add(position, "end_of_day", leftover=True)
    for position in end_of_day:
        if position["holding_type"] in due_types:
            add(position, "end_of_day")
    for position in get_closing_positions(conn):
        add(position, position["last_exit_reason"])
    for position_id in list(watch.closing):
        if position_id not in seen:
            position = get_open_position(conn, position_id)
            exit_reason = watch.reason(position_id)
            if position is None:
                watch.forget(position_id)
            elif not _drop_if_stale(conn, watch, position, session_open):
                add(position, exit_reason)
    return plan

def _protected(conn, position_id: int) -> bool:
    """Return True when the position has exit legs and every one of them is still working at Alpaca"""
    legs = [order for order in get_position_orders(conn, position_id) if order["parent_order_id"] is not None]
    return bool(legs) and all(leg["status"] not in DONE_STATUSES for leg in legs)

def _drop_if_stale(conn, watch, position: dict, session_open: datetime) -> bool:
    """Drop a signal handoff from an earlier session that the bot provably never touched: its close never started
    cancelling and its stop and target are all still working (6.5c D4); return True when dropped. A bug checking it
    keeps it closing."""
    closing = watch.closing[position["position_id"]]
    handed_earlier = closing.handed_at is not None and closing.handed_at < session_open
    if closing.exit_reason != "signal" or closing.touched or not handed_earlier:
        return False
    try:
        if not _protected(conn, position["position_id"]):
            return False
        _drop_stale_handoff(watch, position)
    except pyodbc.Error:
        raise
    except Exception as error:
        trades_log.error(f"Checking the old handoff of position {position['position_id']} hit a bug; it keeps "
                         "closing", exc_info=error)
        return False
    return True

def _drop_stale_handoff(watch, position: dict):
    """Forget a signal sell handed to the sweep in an earlier session that never touched anything (its stop and target
    still work); its strategy sells it if it signals again (6.5c D4). It's forgotten only once the alert is out, so a
    bug alerting it keeps the close going."""
    position_id = position["position_id"]
    since = watch.closing[position_id].handed_at
    message = (f"Position {position_id} ({position['strategy']} {position['ticker']}): its sell signal from "
               f"{since:%Y-%m-%d} couldn't go out that day and nothing was sent, so its stop and target still work. "
               f"It's dropped at today's open; {position['strategy']} sells it if it signals again.")
    trades_log.warning(message)
    send("health", message)
    watch.forget(position_id)

def _cancel_open_buys(broker, buys: list) -> list:
    """Cancel day buys still waiting at the close, so none can fill after the sweep; return their client_order_ids"""
    cancelled = []
    for buy in buys:
        if buy["alpaca_order_id"] is None:
            trades_log.warning(f"Can't cancel {buy['client_order_id']} at the close yet: it's {buy['status']} with "
                               "no Alpaca ID (settle_stuck_orders looks it up)")
            continue
        try:
            broker.cancel_order(buy["alpaca_order_id"])
        except OrderRejected as error:
            trades_log.info(f"Cancel of {buy['client_order_id']} at the close refused ({error}); it's already done")
            continue
        except BrokerUnavailable as error:
            trades_log.warning(f"Cancel of {buy['client_order_id']} at the close failed: {error}")
            continue
        trades_log.warning(f"Cancelled {buy['strategy']} buy of {buy['ticker']} ({buy['client_order_id']}) at the "
                           f"end-of-day close: it was still {buy['status']}")
        cancelled.append(buy["client_order_id"])
    return cancelled

def _alert_if_stuck(watch, position: dict, exit_reason: str, result: ExitResult, now: datetime):
    """Send one critical alert when a close has run CLOSING_ALERT_MINUTES without its sell going out"""
    if result.status in DONE_TRYING or not watch.stuck(position["position_id"], now, CLOSING_ALERT_MINUTES):
        return
    send_critical(f"Position {position['position_id']} ({position['strategy']} {position['ticker']}) is still open "
                  f"{CLOSING_ALERT_MINUTES} minutes after the bot started closing it ({exit_reason}): "
                  f"{result.status} {result.detail}. Its stop may already be cancelled; the bot keeps trying "
                  "every minute.")

def run_exits(conn, broker, calendar: dict, now: datetime, watch, book: ShareBook | None = None,
              prices: dict | None = None, sleep=time.sleep) -> ExitReport:
    """Close every position that has to close now; safe to call every minute

    Runs only in regular hours. Closes, in this order: day positions opened on an earlier trading day (one
    critical alert each), day positions once END_OF_DAY_CLOSE_MINUTES before the close is reached (after
    cancelling day buys still waiting), and positions whose close was started but hasn't finished (a signal
    sell is retried with its signal_id; one handed over in an earlier session whose close never started cancelling,
    with its stop and target all still working, is dropped with a health alert instead). Every close draws from the
    cycle's one share count (book), so two positions in one ticker can't oversell. A close that fails on the
    database or hits a bug is rolled back, and the other positions still close; one that failed while its sell may
    be out leaves its ticker spent in the book
    (close_position's sending mark), so that ticker's other positions are left alone (result "spent", exit orders
    untouched) and retried next cycle from a fresh count. A bug (result "error") or a database error (result
    "database_down") is alerted once per position until that position's close goes through to Alpaca (one recovery
    alert), or the position is gone (closed without an alert). Every result gets the stuck-close check. A lost
    connection stops the sweep.

    Parameters:
        conn (Connection): An open database connection
        broker (AlpacaBroker): The broker to cancel and sell through
        calendar (dict): Trading days from market_calendar.get_calendar
        now (datetime): The real time now, timezone-aware
        watch (ExitWatch): What the exits remember between cycles
        book (ShareBook | None): The cycle's one share count, shared with its signal sells; None reads a new one
        prices (dict | None): {ticker: latest price}, saved as each sell's request_price
        sleep (callable): How to wait; tests pass one that doesn't

    Returns:
        An ExitReport
    """
    if not is_market_open(calendar, now):
        return ExitReport("market_closed")
    session_open, session_close = session_times(calendar, now)
    book = ShareBook(broker) if book is None else book
    stamp = _naive_utc(now)
    due_types = [holding_type for holding_type in END_OF_DAY_CLOSE_MINUTES
                 if now >= close_time(session_close, holding_type)]

    try:
        plan = _positions_to_close(conn, watch, due_types, _naive_utc(session_open))
        buys = get_open_buys(conn, due_types)
    except pyodbc.Error as error:
        trades_log.error(f"Exits can't run: the database didn't answer: {error}")
        if due_types and watch.first_time(("database_down", stamp.date())):
            send_critical(f"End-of-day close can't run: the database didn't answer ({error}). Open day positions "
                          "may stay overnight; the bot retries every minute.")
        return ExitReport("database_down", lost_connection=is_connection_error(error))

    cancelled = tuple(_cancel_open_buys(broker, buys))
    if not plan:
        return ExitReport("done", cancelled_buys=cancelled)
    for position, exit_reason, _ in plan:
        watch.start(position["position_id"], exit_reason, stamp)

    results = []
    for position, exit_reason, leftover in plan:
        position_id, ticker = position["position_id"], position["ticker"]
        if leftover and watch.first_time(("leftover", position_id)):
            send_critical(f"Day position {position_id} ({position['strategy']} {ticker}, "
                          f"opened {position['opened_at']:%Y-%m-%d %H:%M} UTC) was still open at today's open. "
                          "Closing it now.")
        signal_id = (watch.signal_id(position_id) or position.get("last_signal_id")) if exit_reason == "signal" \
            else None
        named = f"Closing position {position_id} ({position['strategy']} {ticker}, {exit_reason})"
        try:
            result = close_position(position, exit_reason, conn, broker, book=book,
                                    price=(prices or {}).get(ticker), now=stamp, watch=watch, sleep=sleep,
                                    signal_id=signal_id)
        except pyodbc.Error as error:
            if is_connection_error(error):
                results.append(ExitResult(position_id, "database_down", detail=str(error)))
                trades_log.error(f"Exits stopped at position {position_id}: the database connection was lost: "
                                 f"{error}")
                return ExitReport("done", tuple(results), cancelled, lost_connection=True)
            rollback_quietly(conn, f"the close of position {position_id}")
            trades_log.error(f"Close of position {position_id} failed on the database: {error}; the other "
                             "positions still close")
            result = ExitResult(position_id, "database_down", detail=str(error))
            problem = f"failed on the database: {error}"
        except Exception as error:
            rollback_quietly(conn, f"the close of position {position_id}")
            trades_log.error(f"Close of position {position_id} hit a bug; the other positions still close",
                             exc_info=error)
            result = ExitResult(position_id, "error", detail=f"{type(error).__name__}: {error}")
            problem = f"hit a bug: {type(error).__name__}: {error}"
        else:
            problem = None
        results.append(result)
        if problem is None:
            if result.status in WENT_THROUGH and watch.close_worked(position_id):
                send_critical(f"{named} works again: {result.status}.")
        elif watch.close_failed(position_id):
            send_critical(f"{named} {problem}. The other positions still close; the bot retries it every minute.")
        _alert_if_stuck(watch, position, exit_reason, result, stamp)
    return ExitReport("done", tuple(results), cancelled)
