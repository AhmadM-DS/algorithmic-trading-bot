"""
walk.py
Simulate one shadow buy on the candles after its signal: where it enters and which exit comes first
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
import math

#Third Party Libraries
import pandas as pd

#Local Imports
from data import to_minutes

LABEL_VERSION = "1.0.0"
"""The walk's version, saved with every label it works out"""
FOUR_PLACES = Decimal("0.0001")

@dataclass(frozen=True)
class Exit:
    """Where a simulated buy entered and left, and why it left"""
    entry_price: float
    exit_price: float
    exit_reason: str

def walk(candles: pd.DataFrame, *, time_frame: str, generated_at: datetime, stop: float | None, target: float | None,
         close_at: datetime, as_of: datetime) -> Exit | None:
    """Return where a buy fired at generated_at would have entered and left

    Parameters:
        candles (DataFrame): One ticker's candles with COLUMNS, oldest first
        time_frame (str): The candles' time frame, a key in TIME_FRAMES
        generated_at (datetime): When the signal fired, timezone-aware
        stop (float | None): The buy's stop price
        target (float | None): The buy's target price
        close_at (datetime): When the bot closes the day's positions, timezone-aware
        as_of (datetime): The newest moment the data can show, timezone-aware

    Returns:
        The Exit
    """
    length = pd.Timedelta(minutes=to_minutes(time_frame))
    ends = candles["timestamp"] + length
    rows = candles.loc[(ends > generated_at) & (ends <= min(close_at, as_of))]
    if rows.empty:
        return None
    entry = float(rows.iloc[0]["open"])
    for row in rows.itertuples():
        if stop is not None and row.low <= stop:
            return Exit(entry, float(min(stop, row.open)), "stop_loss")
        if target is not None and row.high >= target:
            return Exit(entry, float(max(target, row.open)), "take_profit")
    if as_of < close_at:
        return None
    return Exit(entry, float(rows.iloc[-1]["close"]), "end_of_day")

def label_pnl(outcome: Exit, *, quantity: int, cost_per_share: float) -> Decimal:
    """Return the simulated buy's P/L after costs: (exit - entry - 2 x cost) x quantity

    Parameters:
        outcome (Exit): Where it entered and left
        quantity (int): The shadow size the risk sizer chose; 0 counts as 1 share
        cost_per_share (float): LABEL_COST_PER_SHARE, charged on the buy and on the sell

    Returns:
        The P/L as a Decimal with four places, like signals.label_pnl

    Raises:
        ValueError if a price isn't a finite number (a bad candle)
    """
    if not all(math.isfinite(price) for price in (outcome.entry_price, outcome.exit_price)):
        raise ValueError(f"Exit {outcome!r} has a price that isn't a finite number. Expected readable candle prices")
    per_share = (Decimal(str(outcome.exit_price)) - Decimal(str(outcome.entry_price))
                 - 2 * Decimal(str(cost_per_share)))
    return (per_share * max(quantity, 1)).quantize(FOUR_PLACES, rounding=ROUND_HALF_UP)
