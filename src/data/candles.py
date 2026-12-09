"""
candles.py
Fetch the last N closed candles for many tickers in one Alpaca request
"""

#Standard Library
from datetime import datetime
from zoneinfo import ZoneInfo
import math

#Third Party Libraries
import pandas as pd
from alpaca.data.requests import StockBarsRequest

#Local Imports
from logger import api_log
from data.time_frames import kind, fetch_as, to_alpaca, data_now, is_closed, to_minutes
from data.market_calendar import NEW_YORK
from config.constants import MARKET_OPEN_TIME, PRICE_ADJUSTMENT

COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]
AGGREGATE = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
EXTENDED_SESSION_MINUTES = 16 * 60
VOLUME_SOURCE = {"1Day": "30Min"}

def trading_days_needed(time_frame: str, lookback: int) -> int:
    """Return how many trading days `lookback` closed candles span, plus one candle's worth as a margin

    Parameters:
        time_frame (str): A key in TIME_FRAMES
        lookback (int): Number of closed candles needed

    Returns:
        The number of trading days

    Raises:
        ValueError if time_frame isn't in TIME_FRAMES
    """
    minutes = to_minutes(time_frame)
    session_minutes = to_minutes("1Day")
    return math.ceil(lookback * minutes / session_minutes) + math.ceil(minutes / session_minutes)

def rows_fetched(time_frame: str, candles: int) -> list:
    """Return the rows one ticker gets back from each request get_candles makes for `candles` candles

    A request covers whole trading days from midnight, so intraday bars come for the whole extended session
    (4:00 to 20:00 New York, EXTENDED_SESSION_MINUTES); a built kind fetches its source; 1Day also fetches its
    VOLUME_SOURCE. The data API budget counts pages from these (APP-12).

    Parameters:
        time_frame (str): A key in TIME_FRAMES
        candles (int): The candles wanted, the larger of the lookback and the preferred count

    Returns:
        One row count per request, in the order get_candles makes them

    Raises:
        ValueError if time_frame isn't in TIME_FRAMES
    """
    days = trading_days_needed(time_frame, candles)
    fetched = [fetch_as(time_frame)] + ([VOLUME_SOURCE[time_frame]] if time_frame in VOLUME_SOURCE else [])
    day_minutes = {frame: to_minutes("1Day") if kind(frame) == "session" else EXTENDED_SESSION_MINUTES
                   for frame in fetched}
    return [math.ceil(days * day_minutes[frame] / to_minutes(frame)) for frame in fetched]

def request_start(as_of: datetime, time_frame: str, lookback: int, calendar: dict,
                  preferred: int = 0) -> pd.Timestamp:
    """Return how far back to ask Alpaca so at least `lookback` candles come back

    Counts back trading days from the calendar, plus one candle's worth as a margin.
    Starts at midnight New York so the first daily candle (stamped midnight) is included.

    Parameters:
        as_of (datetime): The data clock from data_now, in UTC
        time_frame (str): A key in TIME_FRAMES
        lookback (int): Number of closed candles needed
        calendar (dict): Trading days from market_calendar.get_calendar
        preferred (int): More candles wanted, as far back as the calendar goes

    Returns:
        The request start in UTC

    Raises:
        ValueError if the calendar doesn't go back far enough for lookback
    """
    days_needed = trading_days_needed(time_frame, lookback)
    as_of_day = as_of.astimezone(ZoneInfo(NEW_YORK)).date()
    days = [d for d in sorted(calendar) if d <= as_of_day]
    if len(days) < days_needed:
        raise ValueError(f"Calendar has {len(days)} trading days up to {as_of_day}; "
                         f"{lookback} {time_frame} candles need {days_needed}")
    days_wanted = trading_days_needed(time_frame, max(lookback, preferred))
    return pd.Timestamp(days[-min(days_wanted, len(days))]).tz_localize(NEW_YORK).tz_convert("UTC")

def build_request(tickers: list, time_frame: str, start: datetime, end: datetime, profile: dict) -> StockBarsRequest:
    """Return one bars request for every ticker

    Parameters:
        tickers (list): Ticker symbols
        time_frame (str): A key in TIME_FRAMES; built kinds request their source
        start (datetime): Request start in UTC
        end (datetime): Request end in UTC
        profile (dict): The market data profile from get_market_data_profile

    Returns:
        A StockBarsRequest with the profile's feed and PRICE_ADJUSTMENT
    """
    return StockBarsRequest(symbol_or_symbols=tickers, timeframe=to_alpaca(time_frame),
                            start=start, end=end, feed=profile["feed"], adjustment=PRICE_ADJUSTMENT)

def regular_hours_only(df: pd.DataFrame, calendar: dict) -> pd.DataFrame:
    """Return the candles that start between that day's open and close

    Uses the calendar's hours, so early closes work. Only for intraday and built kinds:
    session candles start at midnight and would all be dropped.

    Parameters:
        df (DataFrame): One ticker's candles with COLUMNS
        calendar (dict): Trading days from market_calendar.get_calendar

    Returns:
        The kept candles with COLUMNS and a 0..n index
    """
    keep = []
    for ts in df["timestamp"]:
        day = ts.tz_convert(NEW_YORK).date()
        keep.append(day in calendar and calendar[day]["open"] <= ts < calendar[day]["close"])
    return df.loc[keep].reset_index(drop=True)

def split_by_ticker(df: pd.DataFrame, tickers: list) -> dict:
    """Return Alpaca's (symbol, timestamp) table as one table per ticker

    A ticker with no rows gets an empty table with COLUMNS, so the quality check reports it.

    Parameters:
        df (DataFrame): Alpaca's BarSet.df
        tickers (list): The tickers that were requested

    Returns:
        {ticker: DataFrame with COLUMNS, sorted by timestamp, 0..n index}
    """
    result = {}
    for ticker in tickers:
        if df.empty or ticker not in df.index.get_level_values("symbol"):
            result[ticker] = pd.DataFrame(columns=COLUMNS)
        else:
            result[ticker] = (
                df.loc[ticker].reset_index()
                [COLUMNS]
                .sort_values("timestamp")
                .reset_index(drop=True)
            )
    return result

def build_candles(df: pd.DataFrame, time_frame: str) -> pd.DataFrame:
    """Return built-kind candles (1Hour, 4Hour) made from regular-hours 30Min candles

    Bins start at MARKET_OPEN_TIME. Each day is binned separately so the bins don't
    shift when daylight saving time changes.

    Parameters:
        df (DataFrame): One ticker's 30Min candles after regular_hours_only
        time_frame (str): A built key in TIME_FRAMES

    Returns:
        The built candles with COLUMNS, timestamps in UTC
    """
    if df.empty:
        return df
    length = pd.Timedelta(minutes=to_minutes(time_frame))
    offset = pd.Timedelta(f"{MARKET_OPEN_TIME}:00") % length
    ny = df.set_index(df["timestamp"].dt.tz_convert(NEW_YORK))[COLUMNS[1:]]
    built = (
        ny.groupby(ny.index.date, group_keys=False)
        .apply(lambda day: day.resample(length, offset=offset).agg(AGGREGATE))
        .dropna(subset=["open"])
        .reset_index()
    )
    built["timestamp"] = built["timestamp"].dt.tz_convert("UTC")
    return built[COLUMNS]

def regular_hours_volume(daily: pd.DataFrame, source: pd.DataFrame) -> pd.DataFrame:
    """Return daily candles with volume replaced by that day's regular-hours volume

    Alpaca's daily volume includes pre-market and after-hours. A day with no 30Min
    candles gets NaN so count_empty flags it. The input table isn't changed.

    Parameters:
        daily (DataFrame): One ticker's 1Day candles
        source (DataFrame): The same ticker's 30Min candles after regular_hours_only

    Returns:
        A copy of daily with the new volume
    """
    result = daily.copy()
    if daily.empty:
        return result
    if source.empty:
        result["volume"] = float("nan")
        return result
    per_day = source.groupby(source["timestamp"].dt.tz_convert(NEW_YORK).dt.date)["volume"].sum()
    result["volume"] = result["timestamp"].dt.tz_convert(NEW_YORK).dt.date.map(per_day)
    return result

def closed_only(df: pd.DataFrame, time_frame: str, as_of: datetime, calendar: dict) -> pd.DataFrame:
    """Return the candles that have finished by as_of

    Parameters:
        df (DataFrame): One ticker's candles with COLUMNS
        time_frame (str): A key in TIME_FRAMES
        as_of (datetime): The data clock from data_now, in UTC
        calendar (dict): Trading days from market_calendar.get_calendar

    Returns:
        The closed candles with COLUMNS and a 0..n index
    """
    keep = [is_closed(ts, time_frame, as_of, calendar) for ts in df["timestamp"]]
    return df.loc[keep].reset_index(drop=True)

def fetch(data_client, tickers: list, time_frame: str, start: datetime, end: datetime, profile: dict) -> dict:
    """Return one table per ticker from a single Alpaca request

    Parameters:
        data_client (StockHistoricalDataClient): Alpaca data client from alpaca_client.py
        tickers (list): Ticker symbols
        time_frame (str): A key in TIME_FRAMES
        start (datetime): Request start in UTC
        end (datetime): Request end in UTC
        profile (dict): The market data profile from get_market_data_profile

    Returns:
        {ticker: DataFrame with COLUMNS}
    """
    request = build_request(tickers, time_frame, start, end, profile)
    return split_by_ticker(data_client.get_stock_bars(request).df, tickers)

def get_candles(data_client, tickers: list, time_frame: str, lookback: int, profile: dict, now: datetime,
                calendar: dict, preferred: int = 0) -> dict:
    """Return the last `lookback` closed candles per ticker, in memory, or `preferred` when that's more

    One Alpaca request for all tickers (two for 1Day: the second rebuilds volume).
    Strategies must get a copy (df.copy()) so none can change another's data.
    Alpaca errors aren't caught: the engine decides what a failed fetch means.

    Parameters:
        data_client (StockHistoricalDataClient): Alpaca data client from alpaca_client.py
        tickers (list): Ticker symbols
        time_frame (str): A key in TIME_FRAMES
        lookback (int): Number of closed candles per ticker
        profile (dict): The market data profile from get_market_data_profile
        now (datetime): The current time in UTC
        calendar (dict): Trading days from market_calendar.get_calendar
        preferred (int): More candles wanted, as far back as the calendar goes

    Returns:
        {ticker: DataFrame with COLUMNS, oldest first, at most the larger of lookback and preferred rows}

    Raises:
        ValueError if the calendar doesn't go back far enough for lookback
    """
    as_of = data_now(now, profile)
    start = request_start(as_of, time_frame, lookback, calendar, preferred)
    frames = _in_hours(fetch(data_client, tickers, time_frame, start, as_of, profile), time_frame, calendar)
    if time_frame in VOLUME_SOURCE:
        source = fetch(data_client, tickers, VOLUME_SOURCE[time_frame], start, as_of, profile)
        frames = {t: regular_hours_volume(f, regular_hours_only(source[t], calendar)) for t, f in frames.items()}
    candles = {t: closed_only(f, time_frame, as_of, calendar).tail(max(lookback, preferred)).reset_index(drop=True)
               for t, f in frames.items()}
    empty = [t for t, f in candles.items() if f.empty]
    api_log.debug(f"candles: {time_frame} {len(candles)} tickers, "
                  f"{sum(len(f) for f in candles.values())} candles, empty: {empty or 'none'}")
    return candles

def get_candles_between(data_client, tickers: list, time_frame: str, start: datetime, end: datetime, profile: dict,
                        now: datetime, calendar: dict) -> dict:
    """Return each ticker's regular-hours candles from start up to end that have closed by now's data clock

    One Alpaca request for all tickers. Alpaca errors aren't caught: the caller decides what a failed fetch means.

    Parameters:
        data_client (StockHistoricalDataClient): Alpaca data client from alpaca_client.py
        tickers (list): Ticker symbols
        time_frame (str): An intraday or built key in TIME_FRAMES
        start (datetime): The first candle's earliest start, in UTC
        end (datetime): The last candle's latest end, in UTC
        profile (dict): The market data profile from get_market_data_profile
        now (datetime): The current time in UTC
        calendar (dict): Trading days from market_calendar.get_calendar

    Returns:
        {ticker: DataFrame with COLUMNS, oldest first}

    Raises:
        ValueError for a session time frame (1Day and longer)
    """
    if kind(time_frame) == "session":
        raise ValueError(f"Time frame {time_frame!r} is a session candle. Expected an intraday or built one")
    as_of = data_now(now, profile)
    frames = _in_hours(fetch(data_client, tickers, time_frame, start, min(end, as_of), profile), time_frame, calendar)
    return {t: closed_only(f, time_frame, as_of, calendar) for t, f in frames.items()}

def _in_hours(frames: dict, time_frame: str, calendar: dict) -> dict:
    """Return Alpaca's candles per ticker cut to regular hours (intraday and built kinds) and built up to
    time_frame (built kinds)"""
    if kind(time_frame) != "session":
        frames = {t: regular_hours_only(f, calendar) for t, f in frames.items()}
    if kind(time_frame) == "built":
        frames = {t: build_candles(f, time_frame) for t, f in frames.items()}
    return frames

def lookback_only(candles: dict, time_frame: str, lookback: int, profile: dict, now: datetime, calendar: dict) -> dict:
    """Return the candles get_candles gives with no preferred ones, so fetching more never changes what's read

    Limits both how far back a candle is and how many there are: a thin or halted ticker isn't filled with older ones.

    Parameters:
        candles (dict): {ticker: DataFrame with COLUMNS} from get_candles
        time_frame (str): A key in TIME_FRAMES
        lookback (int): Number of closed candles per ticker
        profile (dict): The market data profile from get_market_data_profile
        now (datetime): The time given to get_candles, in UTC
        calendar (dict): Trading days from market_calendar.get_calendar

    Returns:
        {ticker: DataFrame with COLUMNS, oldest first, at most lookback rows}

    Raises:
        ValueError if the calendar doesn't go back far enough for lookback
    """
    start = request_start(data_now(now, profile), time_frame, lookback, calendar)
    return {t: f.loc[f["timestamp"] >= start].tail(lookback).reset_index(drop=True) for t, f in candles.items()}
