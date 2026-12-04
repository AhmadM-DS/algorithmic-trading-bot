"""
features.py
Every feature the bot saves with a signal, in one place, under FEATURE_VERSION
"""

#Standard Library
from dataclasses import dataclass
from functools import partial
from typing import Callable

#Local Imports
from data import NEW_YORK, session_times
from indicators.indicators import calculate_average_volume, calculate_volatility
from ml.inputs import FeatureInputs

FEATURE_VERSION = "1.0.0"

RETURN_WINDOWS = (1, 5, 20)
VOLATILITY_WINDOW = 20
VOLUME_WINDOW = 20
GAP_CANDLES = 27
"""A full 15Min session (26) plus the previous session's last candle"""

@dataclass(frozen=True)
class Feature:
    """One feature: the function that calculates it and how many closed candles it reads (0 when none)"""
    function: Callable
    candles: int

def entry_price(inputs: FeatureInputs) -> float | None:
    """Return the price the signal was based on

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired

    Returns:
        The price; None on a sell that has none
    """
    return inputs.signal.entry_price

def stop_distance(inputs: FeatureInputs) -> float | None:
    """Return how far below the entry the stop is

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired

    Returns:
        The fraction of the entry, negative when the stop is above it; None without both prices
    """
    entry, stop = inputs.signal.entry_price, inputs.signal.stop_price
    if entry is None or stop is None:
        return None
    return (entry - stop) / entry

def target_distance(inputs: FeatureInputs) -> float | None:
    """Return how far above the entry the target is

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired

    Returns:
        The fraction of the entry; None without both prices
    """
    entry, target = inputs.signal.entry_price, inputs.signal.target_price
    if entry is None or target is None:
        return None
    return (target - entry) / entry

def reward_to_risk(inputs: FeatureInputs) -> float | None:
    """Return the distance to the target over the distance to the stop

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired

    Returns:
        The ratio; None without all three prices, or when the stop isn't below the entry
    """
    entry, stop, target = inputs.signal.entry_price, inputs.signal.stop_price, inputs.signal.target_price
    if entry is None or stop is None or target is None or entry - stop <= 0:
        return None
    return (target - entry) / (entry - stop)

def price_return(inputs: FeatureInputs, window: int) -> float | None:
    """Return how much the last close changed from an earlier close

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired
        window (int): How many candles earlier

    Returns:
        The change as a fraction; None with too few candles
    """
    closes = inputs.candles["close"]
    if len(closes) < window + 1 or closes.iloc[-1 - window] <= 0:
        return None
    return closes.iloc[-1] / closes.iloc[-1 - window] - 1

def volatility(inputs: FeatureInputs, window: int) -> float | None:
    """Return the standard deviation of the last log returns

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired
        window (int): How many log returns

    Returns:
        The standard deviation; None or NaN with too few candles
    """
    if inputs.candles.empty:
        return None
    return calculate_volatility(inputs.candles, window).iloc[-1]

def relative_volume(inputs: FeatureInputs, window: int) -> float | None:
    """Return the last candle's volume over the average of the candles before it

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired
        window (int): How many candles are averaged

    Returns:
        The ratio; None or NaN with too few candles, or when those before it traded nothing
    """
    if inputs.candles.empty:
        return None
    average = calculate_average_volume(inputs.candles, window).shift(1).iloc[-1]
    if average == 0:
        return None
    return inputs.candles["volume"].iloc[-1] / average

def gap(inputs: FeatureInputs) -> float | None:
    """Return today's open against the previous trading day's close

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired

    Returns:
        The change as a fraction; None when the candles don't hold both (today's first candle hasn't closed, the
        history is too short, or the ticker didn't trade that day)
    """
    today = inputs.local_now.date()
    earlier = [day for day in inputs.calendar if day < today]
    if inputs.candles.empty or not earlier:
        return None
    days = inputs.candles["timestamp"].dt.tz_convert(NEW_YORK).dt.date
    opens = inputs.candles.loc[days == today, "open"]
    closes = inputs.candles.loc[days == max(earlier), "close"]
    if opens.empty or closes.empty or closes.iloc[-1] <= 0:
        return None
    return opens.iloc[0] / closes.iloc[-1] - 1

def time_of_day(inputs: FeatureInputs) -> float:
    """Return the New York hour with its minutes as a fraction

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired

    Returns:
        The hour as a float, e.g. 10.5 at 10:30
    """
    return inputs.local_now.hour + inputs.local_now.minute / 60

def minutes_since_open(inputs: FeatureInputs) -> float | None:
    """Return the minutes since today's open in the calendar

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired

    Returns:
        The minutes; None when the market doesn't open today or hasn't yet
    """
    session_open, _ = session_times(inputs.calendar, inputs.now)
    if session_open is None or inputs.now < session_open:
        return None
    return (inputs.now - session_open).total_seconds() / 60

def weekday(inputs: FeatureInputs) -> int:
    """Return New York's day of the week

    Parameters:
        inputs (FeatureInputs): The signal and what was known when it fired

    Returns:
        0 for Monday to 4 for Friday
    """
    return inputs.local_now.weekday()

FEATURES = {
    "stock": {
        "entry_price": Feature(entry_price, candles=0),
        "stop_distance": Feature(stop_distance, candles=0),
        "target_distance": Feature(target_distance, candles=0),
        "reward_to_risk": Feature(reward_to_risk, candles=0),
        **{f"return_{window}": Feature(partial(price_return, window=window), candles=window + 1)
           for window in RETURN_WINDOWS},
        f"volatility_{VOLATILITY_WINDOW}": Feature(partial(volatility, window=VOLATILITY_WINDOW),
                                                   candles=VOLATILITY_WINDOW + 1),
        f"relative_volume_{VOLUME_WINDOW}": Feature(partial(relative_volume, window=VOLUME_WINDOW),
                                                    candles=VOLUME_WINDOW + 1),
        "gap": Feature(gap, candles=GAP_CANDLES),
        "time_of_day": Feature(time_of_day, candles=0),
        "minutes_since_open": Feature(minutes_since_open, candles=0),
        "weekday": Feature(weekday, candles=0),
    },
}
"""{asset class: {name: Feature}}"""

FEATURE_NAMES = tuple(sorted({name for listed in FEATURES.values() for name in listed}))

def feature_candles(asset_class: str) -> int:
    """Return the most closed candles any feature of an asset class reads

    Parameters:
        asset_class (str): A strategy's ASSET_CLASS

    Returns:
        The number of candles, 0 for an asset class with no features; a count that isn't a whole number is left out
        (the builder reports that feature)
    """
    counts = (feature.candles for feature in FEATURES.get(asset_class, {}).values())
    return max((count for count in counts if isinstance(count, int)), default=0)
