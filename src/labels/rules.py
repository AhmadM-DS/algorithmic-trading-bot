"""
rules.py
The shadow labeler's rules, pure: which buys can never be labeled, the label of one buy, and when one is given up
"""

#Standard Library
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import NamedTuple
from zoneinfo import ZoneInfo

#Third Party Libraries
import pandas as pd

#Local Imports
from data import NEW_YORK
from labels.walk import label_pnl, walk
from storage.labels import ShadowBuy

class SimulatedLabel(NamedTuple):
    """One shadow buy's label and how its simulated trade ended ("stop_loss", "take_profit" or "end_of_day")"""
    pnl: Decimal
    exit_reason: str

LABELED_ASSET_CLASSES = ("stock",)
"""Asset classes the walk can price; an option's quantity unit and multiplier come with the OPT tickets"""

def buy_day(buy: ShadowBuy) -> date:
    """Return the New York date a buy fired on

    Parameters:
        buy (ShadowBuy): The shadow buy

    Returns:
        Its trading day
    """
    return buy.generated_at.astimezone(ZoneInfo(NEW_YORK)).date()

def close_time(buy: ShadowBuy, calendar: dict, close_minutes: dict) -> datetime | None:
    """Return when the bot closes the positions of the buy's day and holding type

    Parameters:
        buy (ShadowBuy): The shadow buy
        calendar (dict): Trading days from market_calendar.get_calendar
        close_minutes (dict): END_OF_DAY_CLOSE_MINUTES

    Returns:
        The close time in UTC, or None when the day isn't in the calendar or the holding type has no close time
    """
    session = calendar.get(buy_day(buy))
    if session is None or buy.holding_type not in close_minutes:
        return None
    return session["close"].to_pydatetime() - timedelta(minutes=close_minutes[buy.holding_type])

def skip_reason(buy: ShadowBuy, *, calendar: dict, asset_classes: dict, close_minutes: dict) -> str | None:
    """Return why a buy can never be labeled, or None when it may be (a strategy not loaded or a day not in the
    calendar may change, so they're never a reason)

    Parameters:
        buy (ShadowBuy): The shadow buy
        calendar (dict): Trading days from market_calendar.get_calendar
        asset_classes (dict): {strategy name: its ASSET_CLASS} for the strategies the bot loaded
        close_minutes (dict): END_OF_DAY_CLOSE_MINUTES (the exit rule is chosen by holding type)

    Returns:
        The reason, or None
    """
    if buy.holding_type not in close_minutes:
        return (f"No exit rule for holding type {buy.holding_type!r} yet (END_OF_DAY_CLOSE_MINUTES has "
                f"{list(close_minutes)})")
    asset_class = asset_classes.get(buy.strategy)
    if asset_class is not None and asset_class not in LABELED_ASSET_CLASSES:
        return f"Asset class {asset_class!r} isn't labeled yet. Expected one of {list(LABELED_ASSET_CLASSES)}"
    close_at = close_time(buy, calendar, close_minutes)
    if close_at is not None and buy.generated_at >= close_at:
        return f"Fired at or after the end-of-day close time ({close_at:%H:%M} UTC), so no candle is left to walk"
    return None

def simulate(buy: ShadowBuy, candles: pd.DataFrame, *, calendar: dict, as_of: datetime, asset_classes: dict,
             close_minutes: dict, time_frame: str, cost_per_share: float) -> SimulatedLabel | None:
    """Return the buy's label: the P/L of its simulated trade after costs, at its shadow size (0 counts as 1 share),
    with how that trade ended

    Parameters:
        buy (ShadowBuy): The shadow buy
        candles (DataFrame): Its ticker's candles with COLUMNS, oldest first
        calendar (dict): Trading days from market_calendar.get_calendar
        as_of (datetime): The newest moment the data can show (data_now)
        asset_classes (dict): {strategy name: its ASSET_CLASS} for the strategies the bot loaded
        close_minutes (dict): END_OF_DAY_CLOSE_MINUTES
        time_frame (str): LABEL_TIME_FRAME, the candles' time frame
        cost_per_share (float): LABEL_COST_PER_SHARE

    Returns:
        A SimulatedLabel, or None when it can't be known yet (its strategy isn't loaded, its day isn't in the
        calendar, or its exit hasn't come)

    Raises:
        ValueError (or another of UNREADABLE_ERRORS) when the candles can't be read
    """
    close_at = close_time(buy, calendar, close_minutes)
    if close_at is None or buy.strategy not in asset_classes:
        return None
    outcome = walk(candles, time_frame=time_frame, generated_at=buy.generated_at, stop=buy.stop_price,
                   target=buy.target_price, close_at=close_at, as_of=as_of)
    if outcome is None:
        return None
    return SimulatedLabel(label_pnl(outcome, quantity=buy.sized_quantity or 0, cost_per_share=cost_per_share),
                          outcome.exit_reason)

def expired(buy: ShadowBuy, now: datetime, retry_days: int) -> bool:
    """Return True once a buy with no label is older than retry_days, so it's given up

    Parameters:
        buy (ShadowBuy): The shadow buy
        now (datetime): The current time, timezone-aware
        retry_days (int): LABEL_RETRY_DAYS

    Returns:
        Whether it's given up
    """
    return now - buy.generated_at > timedelta(days=retry_days)
