"""
messages.py
The end-of-day audit's Discord text: one result line per run, the list of new problems and the critical pointer
"""

#Standard Library
from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

#Local Imports
from audit.matching import DAY_KINDS, NOT_BLOCKING_KINDS, TICKER_LENGTH, Failure
from data.market_calendar import NEW_YORK
from errors import UNREADABLE_ERRORS
from logger import audit_log

ASSET_CLASS = "stock"
ASSET_PARTS = {"stock": "stocks"}
QUANTITY_UNITS = {"stock": "shares"}
FILL_KINDS = tuple(kind for kind in DAY_KINDS if kind != "order_fill_mismatch")
UNMATCHED_ALPACA_KINDS = ("missing_in_db", "price_mismatch", "quantity_mismatch")
CENTS = Decimal("0.01")

def _amount(text) -> str:
    """Return a price or cash amount with two decimal places, or more when it has them"""
    value = Decimal(str(text))
    return f"{value:.2f}" if value == value.quantize(CENTS) else f"{value.normalize():f}"

def _quantity(text) -> str:
    """Return a quantity without trailing zeros"""
    return f"{Decimal(str(text)).normalize():f}"

def _fill(side_details: dict) -> str:
    """Return one side's fill as "buy 10 @ 5.00\""""
    return f"{side_details['side']} {_quantity(side_details['quantity'])} @ {_amount(side_details['price'])}"

def _opened(text: str, audit_date: date) -> str:
    """Return when a position opened in New York time, with its date when it isn't the audited day"""
    moment = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(ZoneInfo(NEW_YORK))
    return f"{moment:%H:%M} ET" if moment.date() == audit_date else f"{moment:%Y-%m-%d %H:%M} ET"

def _detail(failure: Failure, audit_date: date) -> str:
    """Return the numbers behind one problem"""
    details = failure.details
    if failure.kind == "missing_in_db":
        return f"Alpaca {_fill(details['alpaca'])}, not in the database"
    if failure.kind == "missing_at_alpaca":
        return f"database {_fill(details['database'])}, not at Alpaca"
    if failure.kind == "price_mismatch":
        return f"Alpaca {_amount(details['alpaca']['price'])}, database {_amount(details['database']['price'])}"
    if failure.kind == "quantity_mismatch":
        return (f"Alpaca {_quantity(details['alpaca']['quantity'])}, database "
                f"{_quantity(details['database']['quantity'])}")
    if failure.kind == "order_fill_mismatch":
        return (f"order {details['client_order_id']} filled {_quantity(details['filled_quantity'])}, its trades hold "
                f"{_quantity(details['quantity_in_trades'])}")
    if failure.kind == "share_mismatch":
        return (f"Alpaca {_quantity(details['alpaca'])} {QUANTITY_UNITS[ASSET_CLASS]}, database "
                f"{_quantity(details['database'])}")
    if failure.kind == "cash":
        moved = ", ".join(f"{item['type']} {_amount(item['net_amount'])}" for item in details["activities"]) or "none"
        return (f"Alpaca {_amount(details['alpaca_cash'])}, expected {_amount(details['expected_cash'])} (difference "
                f"{_amount(details['difference'])}); other activities that day: {moved}")
    if failure.kind == "unreadable_activity":
        return details["error"]
    if failure.kind == "untracked_symbol":
        return (f"{details['symbol']} can't be recorded (the symbol is longer than {TICKER_LENGTH} characters, e.g. "
                "an option); check it by hand")
    if failure.kind == "eod_position_open":
        return (f"{details['holding_type']} position {details['position_id']}, {_quantity(details['quantity'])} "
                f"{QUANTITY_UNITS[ASSET_CLASS]}, opened {_opened(details['opened_at'], audit_date)}, still open after "
                "the close")
    raise NotImplementedError(f"No message format for failure kind {failure.kind!r}")

def key_line(key: tuple) -> str:
    """Return a problem key as text

    Parameters:
        key (tuple): (kind, ticker or None, alpaca_fill_id or None)

    Returns:
        e.g. "price_mismatch on AAPL fill exec-1", "cash"
    """
    kind, ticker, fill_id = key
    noun = " id" if kind == "unreadable_activity" else " fill"
    return kind + (f" on {ticker}" if ticker else "") + (f"{noun} {fill_id}" if fill_id else "")

def _problem_line(failure: Failure, audit_date: date) -> str:
    """Return one bullet line: the problem and its numbers; a carried problem has none, and broken ones are flagged"""
    line = "• " + key_line((failure.kind, failure.ticker, failure.fill_id))
    if "carried_from" in failure.details:
        return line
    try:
        return f"{line}: {_detail(failure, audit_date)}"
    except UNREADABLE_ERRORS as error:
        audit_log.warning(f"Audit message shows {failure.kind} without its numbers; its details can't be read: "
                          f"{type(error).__name__}: {error}")
        return f"{line} (its numbers couldn't be read)"

def blocked_tickers(failures: list) -> list:
    """Return the tickers whose buys these problems block

    Parameters:
        failures (list): Failures

    Returns:
        The tickers, sorted
    """
    return sorted({failure.ticker for failure in failures if failure.kind not in NOT_BLOCKING_KINDS and failure.ticker})

def problem_list(audit_date: date, failures: list) -> str:
    """Return the audit channel's list of a run's new problems, one per line with both sides' numbers

    Parameters:
        audit_date (date): The audited New York day
        failures (list): The run's new Failures

    Returns:
        The message
    """
    return f"Audit of {audit_date} problems:\n" + "\n".join(_problem_line(failure, audit_date) for failure in failures)

def pointer(audit_date: date, failures: list) -> str:
    """Return the critical channel's one-line pointer to a run's new problems

    Parameters:
        audit_date (date): The audited New York day
        failures (list): The run's new Failures

    Returns:
        The message
    """
    blocked = blocked_tickers(failures)
    block = f"buys of {', '.join(blocked)} blocked" if blocked else "no buys blocked"
    return f"Audit of {audit_date} failed: {len(failures)} problem(s), {block}. Details in the audit channel."

def _names(failures: list) -> str:
    """Return each problem once as "kind on TICKER" (just the kind with no ticker), in order"""
    names = [failure.kind + (f" on {failure.ticker}" if failure.ticker else "") for failure in failures]
    return ", ".join(dict.fromkeys(names))

def _bracket(items: list) -> str:
    """Return " (a; b)" for the non-empty items, or nothing"""
    items = [item for item in items if item]
    return f" ({'; '.join(items)})" if items else ""

def _check(name: str, failures: list) -> str:
    """Return "name ✅", or "name ❌ (TICKER, ...)" when the check found problems"""
    if not failures:
        return f"{name} ✅"
    tickers = sorted({failure.ticker for failure in failures if failure.ticker})
    return f"{name} ❌" + _bracket([", ".join(tickers)])

def result_line(audit_date: date, failures: list, counts: dict, *, shares_checked: bool, cash_checked: bool,
                checked_on: date | None = None) -> str:
    """Return the audit channel's one-line result of a saved run: a ✅ / ❌ per check, problems named in brackets

    Parameters:
        audit_date (date): The audited New York day
        failures (list): Every Failure the run saved, carried ones included
        counts (dict): The run's audit_log counts (fills_at_alpaca, fills_in_db, catch_up_fills, audit_fills)
        shares_checked (bool): The run compared shares and open end-of-day positions
        cash_checked (bool): The run compared cash
        checked_on (date | None): Without the now checks, the later day of the batch they're left to

    Returns:
        The message
    """
    def by_kind(*kinds) -> list:
        return [failure for failure in failures if failure.kind in kinds]

    fill_problems = by_kind(*FILL_KINDS)
    late = [f"{counts['catch_up_fills']} recorded by the fill stream's catch-up" if counts["catch_up_fills"] else "",
            f"{counts['audit_fills']} recorded by the audit" if counts["audit_fills"] else ""]
    parts = []
    if counts["fills_at_alpaca"] or counts["fills_in_db"] or fill_problems:
        unmatched = len({failure.fill_id for failure in by_kind(*UNMATCHED_ALPACA_KINDS)})
        parts.append(f"{counts['fills_at_alpaca'] - unmatched} of {counts['fills_at_alpaca']} fills matched"
                     + _bracket([_names(fill_problems), *late]))
        parts.append(_check("orders", by_kind("order_fill_mismatch")))
    else:
        parts.append("no fills")
        if by_kind("order_fill_mismatch"):
            parts.append(_check("orders", by_kind("order_fill_mismatch")))
    if shares_checked:
        parts.append(_check("shares", by_kind("share_mismatch")))
        parts.append(_check("cash", by_kind("cash")) if cash_checked else "cash not checked")
        parts.append(_check("end-of-day positions closed", by_kind("eod_position_open")))
        unchecked = ""
    else:
        carried = by_kind("share_mismatch", "cash", "eod_position_open")
        if carried:
            parts.append(f"still open from earlier runs: {_names(carried)}")
        unchecked = (f" (shares, cash and positions left to the {checked_on} run)" if checked_on
                     else " (shares, cash and positions not checked)")
    blocked = blocked_tickers(failures)
    block = f". Buys of {', '.join(blocked)} blocked; sells still go out." if blocked else ""
    mark = "❌" if failures else "✅"
    return f"Audit of {audit_date} {mark} {ASSET_PARTS[ASSET_CLASS]}: " + ", ".join(parts) + unchecked + block

def not_run_line(audit_date: date, reason: str) -> str:
    """Return the audit channel's line for a run Alpaca didn't answer

    Parameters:
        audit_date (date): The audited New York day
        reason (str): Why it couldn't run

    Returns:
        The message
    """
    return f"Audit of {audit_date} not run: {reason}. The next catch-up audits the day again."
