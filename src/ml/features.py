"""
features.py
Every feature the bot saves with a signal, in one place, under FEATURE_VERSION
"""

#Standard Library
from dataclasses import dataclass
from functools import partial
from typing import Callable

#Third Party Libraries
import pandas as pd

#Local Imports
from data import NEW_YORK, count_missing, lag_seconds, session_times
from indicators.indicators import calculate_average_volume, calculate_volatility
from ml.inputs import MarketInputs
from strategies import Signal

FEATURE_VERSION = "1.1.0"

RETURN_WINDOWS = (1, 5, 20)
VOLATILITY_WINDOW = 20
VOLUME_WINDOW = 20
GAP_CANDLES = 27
"""A full 15Min session (26) plus the previous session's last candle"""
MISSING_WINDOW = 20
SESSION_CANDLES = 26
"""A full 15Min session, enough to reach today's first open on 15Min and longer"""
MARKET_TICKER = "SPY"
"""The market every signal is compared with; its features are named after it"""
MARKET = MARKET_TICKER.lower()

@dataclass(frozen=True)
class Feature:
    """One feature: the function that calculates it, how many closed candles it reads (0 when none), and whether it
    reads the signal (called with (signal, inputs); otherwise with (inputs) only, so the exit slot can reuse it)"""
    function: Callable
    candles: int
    reads_signal: bool = False

def entry_price(signal: Signal, inputs: MarketInputs) -> float | None:
    """Return the price the signal was based on

    Parameters:
        signal (Signal): The signal
        inputs (MarketInputs): What was known when it fired

    Returns:
        The price; None on a sell that has none
    """
    return signal.entry_price

def stop_distance(signal: Signal, inputs: MarketInputs) -> float | None:
    """Return how far below the entry the stop is

    Parameters:
        signal (Signal): The signal
        inputs (MarketInputs): What was known when it fired

    Returns:
        The fraction of the entry, negative when the stop is above it; None without both prices
    """
    entry, stop = signal.entry_price, signal.stop_price
    if entry is None or stop is None:
        return None
    return (entry - stop) / entry

def target_distance(signal: Signal, inputs: MarketInputs) -> float | None:
    """Return how far above the entry the target is

    Parameters:
        signal (Signal): The signal
        inputs (MarketInputs): What was known when it fired

    Returns:
        The fraction of the entry; None without both prices
    """
    entry, target = signal.entry_price, signal.target_price
    if entry is None or target is None:
        return None
    return (target - entry) / entry

def reward_to_risk(signal: Signal, inputs: MarketInputs) -> float | None:
    """Return the distance to the target over the distance to the stop

    Parameters:
        signal (Signal): The signal
        inputs (MarketInputs): What was known when it fired

    Returns:
        The ratio; None without all three prices, or when the stop isn't below the entry
    """
    entry, stop, target = signal.entry_price, signal.stop_price, signal.target_price
    if entry is None or stop is None or target is None or entry - stop <= 0:
        return None
    return (target - entry) / (entry - stop)

def price_return(inputs: MarketInputs, window: int) -> float | None:
    """Return how much the last close changed from an earlier close

    Parameters:
        inputs (MarketInputs): What was known when the decision was made
        window (int): How many candles earlier

    Returns:
        The change as a fraction; None with too few candles
    """
    return _change(inputs.candles["close"], window)

def _change(closes: pd.Series, window: int) -> float | None:
    """Return the last close over the one window candles earlier, minus 1; None with too few or a starting 0"""
    if len(closes) < window + 1 or closes.iloc[-1 - window] <= 0:
        return None
    return closes.iloc[-1] / closes.iloc[-1 - window] - 1

def volatility(inputs: MarketInputs, window: int) -> float | None:
    """Return the standard deviation of the last log returns

    Parameters:
        inputs (MarketInputs): What was known when the decision was made
        window (int): How many log returns

    Returns:
        The standard deviation; None or NaN with too few candles
    """
    if inputs.candles.empty:
        return None
    return calculate_volatility(inputs.candles, window).iloc[-1]

def relative_volume(inputs: MarketInputs, window: int) -> float | None:
    """Return the last candle's volume over the average of the candles before it

    Parameters:
        inputs (MarketInputs): What was known when the decision was made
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

def gap(inputs: MarketInputs) -> float | None:
    """Return today's open against the previous trading day's close

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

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

def time_of_day(inputs: MarketInputs) -> float:
    """Return the New York hour with its minutes as a fraction

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        The hour as a float, e.g. 10.5 at 10:30
    """
    return inputs.local_now.hour + inputs.local_now.minute / 60

def minutes_since_open(inputs: MarketInputs) -> float | None:
    """Return the minutes since today's open in the calendar

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        The minutes; None when the market doesn't open today or hasn't yet
    """
    session_open, _ = session_times(inputs.calendar, inputs.now)
    if session_open is None or inputs.now < session_open:
        return None
    return (inputs.now - session_open).total_seconds() / 60

def weekday(inputs: MarketInputs) -> int:
    """Return New York's day of the week

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        0 for Monday to 4 for Friday
    """
    return inputs.local_now.weekday()

def data_lag(inputs: MarketInputs) -> int | None:
    """Return the seconds between the end of the newest candle and now, the data plan's delay included

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        The seconds; None without candles
    """
    return lag_seconds(inputs.candles, inputs.time_frame, inputs.now, inputs.calendar)

def missing_candles(inputs: MarketInputs, window: int) -> int | None:
    """Return how many candles the market was open for are missing between the newest window + 1 candles

    Parameters:
        inputs (MarketInputs): What was known when the decision was made
        window (int): The candle-count window it describes, e.g. return_20's

    Returns:
        The count; None with fewer than window + 1 candles, so the span it covers is always the same
    """
    if len(inputs.candles) < window + 1:
        return None
    return count_missing(inputs.candles, inputs.time_frame, inputs.calendar)

def _market(inputs: MarketInputs) -> pd.DataFrame | None:
    """Return the market's candles, or None when there are none or its newest is older than the ticker's (stale)"""
    market = inputs.market_candles
    if market is None or market.empty:
        return None
    if not inputs.candles.empty and market["timestamp"].max() < inputs.candles["timestamp"].max():
        return None
    return market

def market_return(inputs: MarketInputs, window: int) -> float | None:
    """Return how much the market's last close changed from an earlier close

    Parameters:
        inputs (MarketInputs): What was known when the decision was made
        window (int): How many candles earlier

    Returns:
        The change as a fraction; None with too few market candles, or when they're missing or stale
    """
    market = _market(inputs)
    return None if market is None else _change(market["close"], window)

def market_day_return(inputs: MarketInputs) -> float | None:
    """Return how much the market moved since today's open: its last close over its first open today

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        The change as a fraction; None before today's first candle closes, when its candles no longer reach back to
        the calendar's open (later in the day on 5Min and 1Min), or when the market's candles are missing or stale
    """
    market = _market(inputs)
    session_open, _ = session_times(inputs.calendar, inputs.now)
    if market is None or session_open is None:
        return None
    today = market.loc[market["timestamp"].dt.tz_convert(NEW_YORK).dt.date == inputs.local_now.date()]
    if today.empty or today["timestamp"].iloc[0] != session_open or today["open"].iloc[0] <= 0:
        return None
    return today["close"].iloc[-1] / today["open"].iloc[0] - 1

def open_positions(inputs: MarketInputs) -> int | None:
    """Return how many positions the bot has open or on their way (unfilled buys), every strategy's

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        The count; None without a risk snapshot
    """
    return None if inputs.bot is None else inputs.bot.open_positions

def _live(inputs: MarketInputs) -> bool:
    """Return whether the deciding strategy trades live with a budget, so its own numbers mean something"""
    return inputs.bot is not None and inputs.bot.strategy_mode == "live" and inputs.bot.strategy_budget > 0

def strategy_open_positions(inputs: MarketInputs) -> int | None:
    """Return how many positions the deciding strategy has open or on their way

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        The count; None without a risk snapshot, or for a strategy that isn't live with a budget
    """
    return inputs.bot.strategy_open_positions if _live(inputs) else None

def strategy_pnl_today(inputs: MarketInputs) -> float | None:
    """Return the deciding strategy's realized P/L today, for this holding type (0 when none closed), over its budget

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        The fraction of the budget; None without a risk snapshot, or for a strategy that isn't live with a budget
    """
    if not _live(inputs):
        return None
    return inputs.bot.strategy_daily_pnl.get(inputs.holding_type, 0.0) / inputs.bot.strategy_budget

def screened(inputs: MarketInputs) -> bool:
    """Return whether the ticker is one of today's screener hits

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        True for a screener hit
    """
    return inputs.watchlist_source == "screened"

def popular(inputs: MarketInputs) -> bool:
    """Return whether the ticker is on today's list as a popular ticker (not screened)

    Parameters:
        inputs (MarketInputs): What was known when the decision was made

    Returns:
        True for the popular fill; False for a screener hit or a ticker there only for a position
    """
    return inputs.watchlist_source == "popular"

FEATURES = {
    "stock": {
        "entry_price": Feature(entry_price, candles=0, reads_signal=True),
        "stop_distance": Feature(stop_distance, candles=0, reads_signal=True),
        "target_distance": Feature(target_distance, candles=0, reads_signal=True),
        "reward_to_risk": Feature(reward_to_risk, candles=0, reads_signal=True),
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
        "lag_seconds": Feature(data_lag, candles=1),
        f"missing_candles_{MISSING_WINDOW}": Feature(partial(missing_candles, window=MISSING_WINDOW),
                                                     candles=MISSING_WINDOW + 1),
        **{f"{MARKET}_return_{window}": Feature(partial(market_return, window=window), candles=window + 1)
           for window in RETURN_WINDOWS},
        f"{MARKET}_day_return": Feature(market_day_return, candles=SESSION_CANDLES),
        "open_positions": Feature(open_positions, candles=0),
        "strategy_open_positions": Feature(strategy_open_positions, candles=0),
        "strategy_pnl_today": Feature(strategy_pnl_today, candles=0),
        "screened": Feature(screened, candles=0),
        "popular": Feature(popular, candles=0),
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
