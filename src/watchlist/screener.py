"""
screener.py
Screen for momentum tickers: Financial Modeling Prep (FMP) for today's gainers, yfinance for relative volume and float
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo
import math
import time

#Third Party Library
import pandas as pd
import requests
import yfinance as yf

#Local imports
import credentials
from config.constants import (FMP_TIMEOUT_SECONDS, MAX_RETRIES, RELATIVE_VOLUME_INTERVAL,
                              RELATIVE_VOLUME_LOOKBACK_DAYS, RETRY_BACKOFF_SECONDS, YFINANCE_TIMEOUT_SECONDS)
from data import NEW_YORK
from logger import health_log, routine_log
from storage.fills import fits_ticker

BASE_URL = "https://financialmodelingprep.com/stable"
GAINERS_ENDPOINT = "biggest-gainers"
READ_ERRORS = (KeyError, TypeError, ValueError, ArithmeticError, AttributeError)
UNREADABLE = "unreadable"
YFINANCE = "yfinance"
UNEXPECTED = "error"
OUT_OF_TIME = "out_of_time"
MIN_FAILED_FOR_OUTAGE = 2

class ScreenerUnavailable(Exception):
    """FMP or yfinance didn't answer, so the screen can't tell a quiet day from an outage; the run is tried again"""

class YFinanceEmpty(Exception):
    """yfinance gave back no history at all for a ticker: it swallows its own errors and answers empty"""

LOOKUP_ERRORS = (YFinanceEmpty, requests.exceptions.RequestException, yf.exceptions.YFException,
                 OSError) + READ_ERRORS

@dataclass(frozen=True)
class Screened:
    """One screen's hits, in FMP's order, how many candidates were skipped, by cause (unreadable, yfinance, error,
    out_of_time), and how many candidates' lookups ran (failed ones included)"""
    hits: tuple = ()
    skipped: dict = field(default_factory=dict)
    checked: int = 0

    @property
    def failed(self) -> int:
        """Return the candidates checked whose lookups failed (yfinance or an unexpected error)"""
        return self.skipped.get(YFINANCE, 0) + self.skipped.get(UNEXPECTED, 0)

    @property
    def late(self) -> int:
        """Return the candidates left unchecked at the time limit"""
        return self.skipped.get(OUT_OF_TIME, 0)

def _get(endpoint: str, max_seconds: float, clock) -> object:
    """Return FMP's parsed JSON answer from a `stable` endpoint, or None when it didn't answer within max_seconds

    Timeouts, connection errors and 429 / 5xx answers are tried again after a backoff wait while time is left; each
    try's timeout is cut to the time left. Other 4xx answers aren't tried again: retrying won't fix them.

    Parameters:
        endpoint (str): The endpoint under BASE_URL
        max_seconds (float): The whole call's time limit, tries and waits included
        clock (callable): Seconds on a steady clock

    Returns:
        The parsed JSON, or None
    """
    fmp_api_key = credentials.require("FMP_API_KEY")
    url = f"{BASE_URL}/{endpoint}"
    deadline = clock() + max_seconds
    for attempt in range(1, MAX_RETRIES + 1):
        timeout = min(FMP_TIMEOUT_SECONDS, deadline - clock())
        if timeout <= 0:
            health_log.error(f"FMP '{endpoint}' had no time left of its {max_seconds}s limit")
            return None
        try:
            response = requests.get(url, headers={"apikey": fmp_api_key}, timeout=timeout)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.HTTPError as error:
            status = error.response.status_code
            if status != 429 and status < 500:
                health_log.error(f"FMP '{endpoint}' failed with status {status}: {error.response.text[:300]}")
                return None
            failure = f"returned {status}"
        except requests.exceptions.JSONDecodeError:
            health_log.error(f"FMP '{endpoint}' answered with invalid JSON")
            return None
        except requests.exceptions.RequestException as error:
            failure = f"failed ({error})"
        wait = RETRY_BACKOFF_SECONDS * attempt
        if attempt == MAX_RETRIES or clock() + wait >= deadline:
            health_log.error(f"FMP '{endpoint}' {failure} on try {attempt}/{MAX_RETRIES}; giving up within the "
                             f"{max_seconds}s limit")
            return None
        health_log.warning(f"FMP '{endpoint}' {failure}, retrying in {wait}s (try {attempt}/{MAX_RETRIES})")
        time.sleep(wait)
    return None

def get_gainers(max_seconds: float, clock=time.monotonic) -> list:
    """Return today's biggest percentage gainers market-wide, FMP's entries as given

    Parameters:
        max_seconds (float): The time limit for FMP's answer, retries included
        clock (callable): Seconds on a steady clock

    Returns:
        A list of FMP's entries ({"symbol", "price", "changesPercentage", ...}); empty on a day with none

    Raises:
        ScreenerUnavailable when FMP didn't answer or answered with something other than a list
    """
    data = _get(GAINERS_ENDPOINT, max_seconds, clock)
    if not isinstance(data, list):
        raise ScreenerUnavailable(f"FMP's '{GAINERS_ENDPOINT}' gave no list of gainers ({type(data).__name__})")
    return data

def relative_volume_from(history: pd.DataFrame, today: date, lookback_days: int) -> float | None:
    """Return today's volume so far over the average of the earlier days' volume up to the same time of day

    Pre-market bars count, so a screen at the open has volume to compare (BUG-11). Today's last bar is still filling,
    so it and the same slot on earlier days are left out. An earlier day with no bars by that time counts as zero.

    Parameters:
        history (DataFrame): Intraday bars with a Volume column and a timezone-aware time index
        today (date): The New York trading date
        lookback_days (int): Earlier trading days to average (RELATIVE_VOLUME_LOOKBACK_DAYS)

    Returns:
        The ratio, or None when there are fewer than lookback_days earlier days, no closed bar today, no earlier
        volume, or a volume that isn't a number
    """
    volumes = history["Volume"]
    if isinstance(volumes, pd.DataFrame):
        volumes = volumes.squeeze(axis="columns")
    stamps = volumes.index.tz_convert(NEW_YORK)
    dates, clock_times = stamps.date, stamps.time
    closed_today = volumes[dates == today].iloc[:-1]
    earlier_days = sorted({day for day in dates if day < today})[-lookback_days:]
    if closed_today.empty or len(earlier_days) < lookback_days:
        return None
    cut = closed_today.index.tz_convert(NEW_YORK)[-1].time()
    in_window = volumes[(dates >= earlier_days[0]) & (dates < today) & (clock_times <= cut)]
    by_day = in_window.groupby(in_window.index.tz_convert(NEW_YORK).date).sum()
    average = sum(by_day.get(day, 0) for day in earlier_days) / lookback_days
    ratio = float(closed_today.sum()) / average if average else None
    return ratio if ratio is not None and math.isfinite(ratio) else None

def get_relative_volume(symbol: str) -> float | None:
    """Return the ticker's relative volume at this time of day (relative_volume_from), from yfinance's intraday bars

    Parameters:
        symbol (str): The ticker symbol

    Returns:
        The ratio, or None when there's too little to compare (a new listing)

    Raises:
        YFinanceEmpty when yfinance gave back no history at all
    """
    history = yf.download(symbol, period=f"{RELATIVE_VOLUME_LOOKBACK_DAYS + 5}d",
                          interval=RELATIVE_VOLUME_INTERVAL, prepost=True, progress=False,
                          timeout=YFINANCE_TIMEOUT_SECONDS, multi_level_index=False)
    if history is None or history.empty:
        raise YFinanceEmpty(f"yfinance gave no history for {symbol}")
    return relative_volume_from(history, datetime.now(ZoneInfo(NEW_YORK)).date(), RELATIVE_VOLUME_LOOKBACK_DAYS)

def get_float_shares(symbol: str) -> float | None:
    """Return the ticker's floating share count from yfinance, or None when yfinance doesn't have one

    Parameters:
        symbol (str): The ticker symbol

    Returns:
        The float, or None
    """
    return yf.Ticker(symbol).get_info().get("floatShares")

def _is_number(value) -> bool:
    """Return True for a finite int or float that isn't a bool"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def _candidate(entry, filters: dict) -> tuple:
    """Return (symbol, passes the price and change filters) for one FMP entry

    Raises:
        ValueError (or another of READ_ERRORS) when the entry can't be read or its symbol doesn't fit the ticker column
    """
    symbol, price, change = entry["symbol"], entry["price"], entry["changesPercentage"]
    if not isinstance(symbol, str) or not symbol or not fits_ticker(symbol):
        raise ValueError(f"symbol {symbol!r}")
    if not _is_number(price) or not _is_number(change):
        raise ValueError(f"{symbol}: price {price!r}, change {change!r}")
    return symbol, filters["price_min"] <= price <= filters["price_max"] and change > filters["change_min"]

def _check(symbol: str, filters: dict, relative_volume, float_shares, late) -> bool | None:
    """Return whether a candidate passes the relative volume and float filters, or None when the time ran out after
    the volume lookup (the float lookup has no timeout of its own, so it isn't started late); raises when a lookup
    fails"""
    volume = relative_volume(symbol)
    if volume is None or volume <= filters["relative_volume_min"]:
        return False
    if late():
        return None
    shares = float_shares(symbol)
    return shares is not None and filters["float_min"] <= shares <= filters["float_max"]

def screen(filters: dict, max_seconds: float, *, gainers=get_gainers, relative_volume=get_relative_volume,
           float_shares=get_float_shares, clock=time.monotonic) -> Screened:
    """Screen today's gainers down to the tickers inside every filter (6.6 D3)

    One bad candidate (an entry that can't be read, a symbol too long for the ticker column, a lookup that raised) is
    skipped and counted and the rest go on; a symbol FMP lists twice is checked once. FMP gets max_seconds for its
    answer, and candidates not started within max_seconds of the start, or whose float lookup would start after it,
    are skipped and counted.

    Parameters:
        filters (dict): price_min, price_max, change_min, relative_volume_min, float_min, float_max
            (DEFAULT_FILTERS)
        max_seconds (float): SCREENER_MAX_SECONDS
        gainers, relative_volume, float_shares (callable): FMP and yfinance lookups; tests pass fakes
        clock (callable): Seconds on a steady clock

    Returns:
        A Screened with the hits in FMP's order

    Raises:
        ScreenerUnavailable when FMP didn't answer, no entry of its answer could be read, the time limit passed before
        any candidate was checked, or every candidate checked (at least MIN_FAILED_FOR_OUTAGE) failed
    """
    started = clock()
    skipped = {}
    skip = lambda cause, count=1: skipped.__setitem__(cause, skipped.get(cause, 0) + count)
    entries = gainers(max_seconds)
    candidates = []
    for entry in entries:
        try:
            symbol, passes = _candidate(entry, filters)
        except READ_ERRORS as error:
            health_log.warning(f"Screener skipped an unreadable FMP entry: {type(error).__name__}: {error}")
            skip(UNREADABLE)
            continue
        if passes and symbol not in candidates:
            candidates.append(symbol)
    if entries and skipped.get(UNREADABLE) == len(entries):
        raise ScreenerUnavailable(f"none of FMP's {len(entries)} entries could be read (unreadable)")
    late = lambda: clock() - started > max_seconds
    hits, checked = [], 0
    for index, symbol in enumerate(candidates):
        if late():
            skip(OUT_OF_TIME, len(candidates) - index)
            break
        passes, failure = False, None
        try:
            passes = _check(symbol, filters, relative_volume, float_shares, late)
        except LOOKUP_ERRORS as error:
            health_log.warning(f"Screener skipped {symbol}: yfinance failed: {type(error).__name__}: {error}")
            failure = YFINANCE
        except Exception:
            health_log.exception(f"Screener skipped {symbol}: an unexpected error")
            failure = UNEXPECTED
        if passes is None:
            skip(OUT_OF_TIME, len(candidates) - index)
            break
        checked += 1
        if failure:
            skip(failure)
        elif passes:
            hits.append(symbol)
    if candidates and not checked:
        raise ScreenerUnavailable(f"the {max_seconds}s time limit passed before any of {len(candidates)} candidates "
                                  "was checked")
    failed = skipped.get(YFINANCE, 0) + skipped.get(UNEXPECTED, 0)
    if checked >= MIN_FAILED_FOR_OUTAGE and failed == checked:
        raise ScreenerUnavailable(f"every one of {checked} candidates failed (yfinance {skipped.get(YFINANCE, 0)}, "
                                  f"error {skipped.get(UNEXPECTED, 0)})")
    routine_log.info(f"Screener: {len(hits)} hits from {len(candidates)} candidates, skipped {skipped or 'none'}: "
                     f"{hits}")
    return Screened(tuple(hits), skipped, checked)
