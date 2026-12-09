"""
budget.py
The data API budget: how many data calls the busiest minute makes, and the most tickers that fit the market
data plan's limit
"""

#Standard Library
import math

#Local Imports
from config.constants import ALPACA_PAGE_ROWS
from data.candles import rows_fetched

PRICE_CALLS_PER_CYCLE = 1
MARKET_TICKERS = 1
SECONDS_PER_MINUTE = 60

def estimate_data_calls(time_frames: dict, tickers: int, cycle_seconds: int, page_rows: int = ALPACA_PAGE_ROWS) -> int:
    """Return the data calls of the busiest minute: every time frame's candles due at once, plus the latest prices

    Each candle request gets every ticker and the market's rows (rows_fetched) and costs one call per page; each
    cycle that starts in the minute makes one latest-price request.

    Parameters:
        time_frames (dict): {time frame: candles each ticker reads}, the most any strategy on it needs
        tickers (int): Tickers fetched, the market's aside
        cycle_seconds (int): CYCLE_SECONDS
        page_rows (int): Rows Alpaca sends per call

    Returns:
        The number of calls
    """
    calls = math.ceil(SECONDS_PER_MINUTE / cycle_seconds) * PRICE_CALLS_PER_CYCLE
    for time_frame, candles in time_frames.items():
        for rows in rows_fetched(time_frame, candles):
            calls += max(1, math.ceil((tickers + MARKET_TICKERS) * rows / page_rows))
    return calls

def fit_tickers(time_frames: dict, max_tickers: int, cycle_seconds: int, limit: int, held: int = 0,
                page_rows: int = ALPACA_PAGE_ROWS) -> int:
    """Return the most watchlist tickers, up to max_tickers, whose busiest minute stays within limit, with room for
    held tickers off the list

    Parameters:
        time_frames (dict): {time frame: candles each ticker reads}
        max_tickers (int): MAX_TICKERS
        cycle_seconds (int): CYCLE_SECONDS
        limit (int): The plan's data_max_calls
        held (int): Held tickers the cycle may fetch on top of the list (MAX_OPEN_POSITIONS)
        page_rows (int): Rows Alpaca sends per call

    Returns:
        A ticker count from 0 to max_tickers; 0 when even the fixed calls are over the limit
    """
    for tickers in range(max_tickers, -1, -1):
        if estimate_data_calls(time_frames, tickers + held, cycle_seconds, page_rows) <= limit:
            return tickers
    return 0
