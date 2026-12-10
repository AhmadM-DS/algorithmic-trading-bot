"""
checks.py
The pre-order checks: pure rules on a request and the OrderFacts, each returning a skip code or None
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime

#Local Imports
from config.constants import LAST_BUY_MINUTES_BEFORE_CLOSE, MAX_PRICE_MOVE_OF_STOP
from execution import bracket_prices_valid
from order_review.facts import OrderFacts
from risk.decisions import RiskRequest

ORDER_CHECK_CODES = ("invalid_exit_prices", "market_closed", "too_late_to_buy", "not_tradable", "open_order",
                     "stale_price", "price_moved")

@dataclass(frozen=True)
class PriceCheck:
    """A buy's price as the strategy saw it next to the latest real trade, saved as an order_reviews row

    check_price, check_price_at and price_move are None when the ticker had no trade to check against.
    """
    signal_price: float
    check_price: float | None
    check_price_at: datetime | None
    price_feed: str
    price_move: float | None
    max_price_move: float

    def age_seconds(self, as_of: datetime) -> float | None:
        """Return how old the check price is at as_of

        Parameters:
            as_of (datetime): The moment to measure from, timezone-aware

        Returns:
            The age in seconds, or None without a check price
        """
        return None if self.check_price_at is None else (as_of - self.check_price_at).total_seconds()

def last_buy_minutes(request: RiskRequest) -> int | None:
    """Return how many minutes before the close new buys stop for this request

    Parameters:
        request (RiskRequest): The buy

    Returns:
        The minutes, or None for no cutoff before the close
    """
    return LAST_BUY_MINUTES_BEFORE_CLOSE.get(request.signal.holding_type)

def price_check(request: RiskRequest, facts: OrderFacts) -> PriceCheck | None:
    """Compare a buy's signal price with the ticker's latest trade

    The allowed move is MAX_PRICE_MOVE_OF_STOP of the way from the signal price to the stop. A buy whose stop is
    missing or not below its price gets no check (check_exit_prices skips it).

    Parameters:
        request (RiskRequest): The buy, at the price the strategy decided on
        facts (OrderFacts): This cycle's facts

    Returns:
        The PriceCheck, or None if the stop can't give a limit
    """
    stop = request.signal.stop_price
    if stop is None or not 0 < stop < request.price:
        return None
    max_move = MAX_PRICE_MOVE_OF_STOP * (request.price - stop) / request.price
    trade = facts.latest_trade(request.signal.ticker)
    if trade is None:
        return PriceCheck(request.price, None, None, facts.price_feed, None, max_move)
    move = (trade.price - request.price) / request.price
    return PriceCheck(request.price, trade.price, trade.at, facts.price_feed, move, max_move)

def is_fresh(check: PriceCheck | None, facts: OrderFacts) -> bool:
    """Check whether the check price is recent enough to trust

    Parameters:
        check (PriceCheck | None): The buy's price check
        facts (OrderFacts): This cycle's facts

    Returns:
        True if it is
    """
    age = None if check is None else check.age_seconds(facts.as_of)
    return age is not None and age <= facts.max_price_age_seconds

def send_price(request: RiskRequest, facts: OrderFacts) -> float:
    """Return the price a buy is sized and sent at: the latest trade when it's fresh, else the signal's price

    Parameters:
        request (RiskRequest): The buy
        facts (OrderFacts): This cycle's facts

    Returns:
        The price
    """
    check = price_check(request, facts)
    return check.check_price if is_fresh(check, facts) else request.price

def check_market_open(request: RiskRequest, facts: OrderFacts) -> str | None:
    """Block an order while the market is closed

    Parameters:
        request (RiskRequest): The signal
        facts (OrderFacts): This cycle's facts

    Returns:
        "market_closed" or None
    """
    return None if facts.market_open() else "market_closed"

def check_last_buy_time(request: RiskRequest, facts: OrderFacts) -> str | None:
    """Block a buy too close to that day's close, only while the market is open

    Parameters:
        request (RiskRequest): The signal
        facts (OrderFacts): This cycle's facts

    Returns:
        "too_late_to_buy" or None
    """
    if not facts.market_open():
        return None
    minutes, left = last_buy_minutes(request), facts.minutes_to_close()
    return "too_late_to_buy" if minutes is not None and left is not None and left <= minutes else None

def check_tradable(request: RiskRequest, facts: OrderFacts) -> str | None:
    """Block a buy of a ticker Alpaca can't trade (tickers.is_active = 0)

    Parameters:
        request (RiskRequest): The signal
        facts (OrderFacts): This cycle's facts

    Returns:
        "not_tradable" or None
    """
    return "not_tradable" if request.signal.ticker in facts.inactive_tickers else None

def check_open_order(request: RiskRequest, facts: OrderFacts) -> str | None:
    """Block a second buy (or sell) while this strategy already has one out for the ticker

    Parameters:
        request (RiskRequest): The signal
        facts (OrderFacts): This cycle's facts

    Returns:
        "open_order" or None
    """
    found = facts.has_open_order(request.strategy_id, request.signal.ticker, request.signal.side)
    return "open_order" if found else None

def check_stale_price(request: RiskRequest, facts: OrderFacts) -> str | None:
    """Block a buy with no recent trade to check its price against

    Parameters:
        request (RiskRequest): The signal
        facts (OrderFacts): This cycle's facts

    Returns:
        "stale_price" or None
    """
    check = price_check(request, facts)
    return "stale_price" if check is not None and not is_fresh(check, facts) else None

def check_price_moved(request: RiskRequest, facts: OrderFacts) -> str | None:
    """Block a buy whose price moved more than its limit since the strategy decided

    Parameters:
        request (RiskRequest): The signal
        facts (OrderFacts): This cycle's facts

    Returns:
        "price_moved" or None
    """
    check = price_check(request, facts)
    if not is_fresh(check, facts):
        return None
    return "price_moved" if abs(check.price_move) > check.max_price_move else None

def check_exit_prices(request: RiskRequest, facts: OrderFacts) -> str | None:
    """Block a buy whose stop or target is missing, or not at least a cent on the right side of the send price

    The stop and target are rounded to the tick first.

    Parameters:
        request (RiskRequest): The signal
        facts (OrderFacts): This cycle's facts

    Returns:
        "invalid_exit_prices" or None
    """
    signal = request.signal
    valid = bracket_prices_valid(send_price(request, facts), signal.stop_price, signal.target_price)
    return None if valid else "invalid_exit_prices"

BUY_CHECKS = {
    "day": (
        check_exit_prices,
        check_market_open,
        check_last_buy_time,
        check_tradable,
        check_open_order,
        check_stale_price,
        check_price_moved,
    ),
}

SELL_CHECKS = (
    check_market_open,
    check_open_order,
)
