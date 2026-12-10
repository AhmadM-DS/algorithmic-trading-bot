"""
settings_check.py
Check the app-wide settings once at startup: a bad one falls back to a safe value and is reported, never a crash
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import datetime, time
import math
import re

#Local Imports
from config import constants
from config.constants import MARKET_DATA_PROFILES, ORDERS_PROBE_MAX_SECONDS
from engine.ordering import BUY_ORDERS
from logger import health_log
from ml import ENTRY_MODELS, PassAll
from storage.watchlist import SCREENER_VERSION_LENGTH

FALLBACKS = {"BUY_ORDER": BUY_ORDERS[0], "STRATEGY_PRIORITY": (), "MARKET_DATA_PLAN": "delayed", "CYCLE_SECONDS": 60,
             "PREMARKET_JOB_TIME": "09:00", "NOTIFY_FAILED_REPORT_TIME": "16:30", "OVERRUN_ALERT_COUNT": 3,
             "CALENDAR_MARGIN_DAYS": 10, "ENTRY_MODEL": PassAll.NAME, "HEALTH_ROLLUP_TIME": "02:00",
             "HEALTH_RAW_DAYS": 14, "DB_FULL_ALERT_PCT": 80, "DB_FULL_CLEAR_PCT": 75,
             "HEALTH_QUERY_SECONDS": 10, "WATCHDOG_START": "09:00", "WATCHDOG_END": "16:30",
             "WATCHDOG_STALE_MINUTES": 5, "ORDERS_PROBE_SECONDS": 5, "DIGEST_MINUTES": 60,
             "SUMMARY_LATEST_TIME": "18:00", "SCREEN_RUN_MINUTES": (0, 15), "SCREEN_RETRY_MINUTES": 15,
             "SCREENER_MAX_SECONDS": 30, "SCREENER_VERSION": "1.0.0"}
DATA_MAX_CALLS_FALLBACK = constants.MAX_CALLS
VERSION_FORMAT = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
MINUTES_PER_DAY = 24 * 60
DIGEST_MIN_MINUTES = 5
TIME_FORMAT = "%H:%M"

@dataclass(frozen=True)
class AppSettings:
    """The app-wide settings the bot runs with, after the startup check"""
    buy_order: str
    strategy_priority: tuple
    market_data_plan: str
    profile: dict
    cycle_seconds: int
    premarket_job_time: time
    failed_report_time: time
    overrun_alert_count: int
    calendar_margin_days: int
    entry_model: object = field(default_factory=PassAll)
    health_rollup_time: time = time(2, 0)
    health_raw_days: int = 14
    db_full_alert_pct: float = 80
    db_full_clear_pct: float = 75
    health_query_seconds: int = 10
    orders_probe_seconds: int = 5
    digest_minutes: int = 60
    summary_latest_time: time = time(18, 0)
    screen_run_minutes: tuple = (0, 15)
    screen_retry_minutes: int = 15
    screener_max_seconds: int = 30
    screener_version: str = "1.0.0"
    data_max_calls: int = DATA_MAX_CALLS_FALLBACK

@dataclass(frozen=True)
class WatchdogSettings:
    """The laptop watchdog's settings after its check: its weekday New York window and its heartbeat age limit"""
    start: time
    end: time
    stale_minutes: int

def configured() -> dict:
    """Return the checked settings as constants.py has them

    Returns:
        {setting name: value} for each name in FALLBACKS that constants.py has; a deleted one is left out, so the
        check reports it missing and falls back
    """
    return {name: getattr(constants, name) for name in FALLBACKS if hasattr(constants, name)}

def _is_int(value) -> bool:
    """Return True for an int that isn't a bool"""
    return isinstance(value, int) and not isinstance(value, bool)

def _is_number(value) -> bool:
    """Return True for a finite int or float that isn't a bool"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def _is_run_minutes(value) -> bool:
    """Return True for a non-empty list or tuple of distinct whole minutes of a day (0 to MINUTES_PER_DAY - 1)"""
    return (isinstance(value, (list, tuple)) and len(value) > 0
            and all(_is_int(run) and 0 <= run < MINUTES_PER_DAY for run in value) and len(set(value)) == len(value))

def _is_version(value) -> bool:
    """Return True for a three-part version like 1.0.0 that fits the screener_version column"""
    return (isinstance(value, str) and len(value) <= SCREENER_VERSION_LENGTH
            and VERSION_FORMAT.fullmatch(value) is not None)

def _parse_time(value) -> time | None:
    """Return value as a time when it's text like "09:00", else None"""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, TIME_FORMAT).time()
    except ValueError:
        return None

class _Checker:
    """Look each setting up, keep it when good, else note the problem and use its fallback"""

    def __init__(self, raw: dict):
        self.raw = raw
        self.problems = []

    def pick(self, name: str, is_good, expected: str, fallback=None):
        """Return the setting when is_good accepts it, else its fallback, with the problem noted

        Parameters:
            name (str): The setting's name
            is_good (callable): Returns True for a usable value
            expected (str): What a usable value looks like, for the problem
            fallback (object): The value to fall back to; FALLBACKS[name] when None

        Returns:
            The setting or its fallback
        """
        fallback = FALLBACKS[name] if fallback is None else fallback
        if name not in self.raw:
            self.problems.append(f"{name} is missing; using {fallback!r}")
            return fallback
        value = self.raw[name]
        if is_good(value):
            return value
        self.problems.append(f"{name} {value!r} isn't {expected}; using {fallback!r}")
        return fallback

    def priority(self) -> tuple:
        """Return STRATEGY_PRIORITY without repeats or entries that aren't text, noting each one dropped

        Returns:
            The kept names, in order
        """
        names = self.pick("STRATEGY_PRIORITY", lambda value: isinstance(value, (list, tuple)), "a list of names")
        kept = []
        for name in names:
            if not isinstance(name, str):
                self.problems.append(f"STRATEGY_PRIORITY entry {name!r} isn't a strategy name; it's left out")
            elif name in kept:
                self.problems.append(f"STRATEGY_PRIORITY names {name!r} more than once; the first is kept")
            else:
                kept.append(name)
        return tuple(kept)

def check_app_settings(raw: dict, profiles: dict = MARKET_DATA_PROFILES, entry_models: dict = ENTRY_MODELS) -> tuple:
    """Check the app-wide settings and return the ones to run with, plus every problem found

    Each bad or missing setting falls back to its value in FALLBACKS, so a bad edit never stops the bot. The caller
    records and alerts each problem.

    Parameters:
        raw (dict): {setting name: value}, from configured()
        profiles (dict): MARKET_DATA_PROFILES
        entry_models (dict): ENTRY_MODELS; the named entry model is built here, once

    Returns:
        (AppSettings, problems), problems a list of readable strings, empty when everything is good
    """
    check = _Checker(raw)
    buy_order = check.pick("BUY_ORDER", lambda value: value in BUY_ORDERS, f"one of {list(BUY_ORDERS)}")
    priority = check.priority()
    plan = check.pick("MARKET_DATA_PLAN", lambda value: isinstance(value, str) and value in profiles,
                      f"one of {list(profiles)}")
    cycle_seconds = check.pick("CYCLE_SECONDS", lambda value: _is_int(value) and value > 0,
                               "a whole number of seconds above 0")
    premarket = check.pick("PREMARKET_JOB_TIME", lambda value: _parse_time(value) is not None, "a time as HH:MM")
    report = check.pick("NOTIFY_FAILED_REPORT_TIME", lambda value: _parse_time(value) is not None, "a time as HH:MM")
    overruns = check.pick("OVERRUN_ALERT_COUNT", lambda value: _is_int(value) and value >= 1,
                          "a whole number of 1 or more")
    margin = check.pick("CALENDAR_MARGIN_DAYS", lambda value: _is_int(value) and value >= 0,
                        "a whole number of 0 or more")
    name = check.pick("ENTRY_MODEL", lambda value: isinstance(value, str) and value in entry_models,
                      f"one of {list(entry_models)}")
    entry_model = _build_entry_model(name, entry_models, check.problems)
    rollup = check.pick("HEALTH_ROLLUP_TIME", lambda value: _parse_time(value) is not None, "a time as HH:MM")
    raw_days = check.pick("HEALTH_RAW_DAYS", lambda value: _is_int(value) and value >= 1,
                          "a whole number of 1 or more")
    full_pct = check.pick("DB_FULL_ALERT_PCT", lambda value: _is_number(value) and 0 < value <= 100,
                          "a number above 0 and at most 100")
    clear_pct = check.pick("DB_FULL_CLEAR_PCT", lambda value: _is_number(value) and 0 < value <= 100,
                           "a number above 0 and at most 100")
    if clear_pct >= full_pct:
        full_pct, clear_pct = FALLBACKS["DB_FULL_ALERT_PCT"], FALLBACKS["DB_FULL_CLEAR_PCT"]
        check.problems.append(f"DB_FULL_CLEAR_PCT {raw.get('DB_FULL_CLEAR_PCT')} isn't below DB_FULL_ALERT_PCT "
                              f"{raw.get('DB_FULL_ALERT_PCT')}; using {full_pct} and {clear_pct}")
    query_seconds = check.pick("HEALTH_QUERY_SECONDS", lambda value: _is_int(value) and value >= 1,
                               "a whole number of 1 or more")
    probe_seconds = check.pick("ORDERS_PROBE_SECONDS",
                               lambda value: _is_int(value) and 1 <= value <= ORDERS_PROBE_MAX_SECONDS,
                               f"a whole number from 1 to {ORDERS_PROBE_MAX_SECONDS}")
    digest_minutes = check.pick("DIGEST_MINUTES",
                                lambda value: _is_int(value) and value >= DIGEST_MIN_MINUTES
                                and MINUTES_PER_DAY % value == 0,
                                f"a whole number of {DIGEST_MIN_MINUTES} or more that splits a day evenly")
    latest = check.pick("SUMMARY_LATEST_TIME", lambda value: _parse_time(value) is not None, "a time as HH:MM")
    runs = check.pick("SCREEN_RUN_MINUTES", _is_run_minutes, "a list of different whole minutes from 0 to 1439")
    retry = check.pick("SCREEN_RETRY_MINUTES", lambda value: _is_int(value) and value >= 1,
                       "a whole number of 1 or more")
    max_seconds = check.pick("SCREENER_MAX_SECONDS", lambda value: _is_int(value) and 1 <= value < cycle_seconds,
                             f"a whole number from 1 to under CYCLE_SECONDS ({cycle_seconds})",
                             fallback=min(FALLBACKS["SCREENER_MAX_SECONDS"], max(1, cycle_seconds // 2)))
    version = check.pick("SCREENER_VERSION", _is_version, "a three-part version like '1.0.0'")
    data_max_calls = profiles[plan].get("data_max_calls")
    if not (_is_int(data_max_calls) and data_max_calls >= 1):
        check.problems.append(f"MARKET_DATA_PROFILES[{plan!r}] data_max_calls {data_max_calls!r} isn't a whole number "
                              f"of 1 or more; using {DATA_MAX_CALLS_FALLBACK}")
        data_max_calls = DATA_MAX_CALLS_FALLBACK
    settings = AppSettings(buy_order=buy_order, strategy_priority=priority, market_data_plan=plan,
                           profile=profiles[plan], cycle_seconds=cycle_seconds,
                           premarket_job_time=_parse_time(premarket), failed_report_time=_parse_time(report),
                           overrun_alert_count=overruns, calendar_margin_days=margin, entry_model=entry_model,
                           health_rollup_time=_parse_time(rollup), health_raw_days=raw_days,
                           db_full_alert_pct=full_pct, db_full_clear_pct=clear_pct,
                           health_query_seconds=query_seconds, orders_probe_seconds=probe_seconds,
                           digest_minutes=digest_minutes, summary_latest_time=_parse_time(latest),
                           screen_run_minutes=tuple(runs), screen_retry_minutes=retry, screener_max_seconds=max_seconds,
                           screener_version=version, data_max_calls=data_max_calls)
    return settings, check.problems

def check_watchdog_settings(raw: dict) -> tuple:
    """Check the watchdog's settings and return the ones to run with, plus every problem found

    Each bad or missing setting falls back, like check_app_settings.

    Parameters:
        raw (dict): {setting name: value}, from configured()

    Returns:
        (WatchdogSettings, problems)
    """
    check = _Checker(raw)
    start = _parse_time(check.pick("WATCHDOG_START", lambda value: _parse_time(value) is not None, "a time as HH:MM"))
    end = _parse_time(check.pick("WATCHDOG_END", lambda value: _parse_time(value) is not None, "a time as HH:MM"))
    stale = check.pick("WATCHDOG_STALE_MINUTES", lambda value: _is_int(value) and value >= 1,
                       "a whole number of 1 or more")
    if start >= end:
        check.problems.append(f"WATCHDOG_START {start:%H:%M} isn't before WATCHDOG_END {end:%H:%M}; using "
                              f"{FALLBACKS['WATCHDOG_START']!r} - {FALLBACKS['WATCHDOG_END']!r}")
        start, end = _parse_time(FALLBACKS["WATCHDOG_START"]), _parse_time(FALLBACKS["WATCHDOG_END"])
    return WatchdogSettings(start=start, end=end, stale_minutes=stale), check.problems

def _build_entry_model(name: str, entry_models: dict, problems: list):
    """Return the entry model built from entry_models, or pass_all with the problem noted when it can't be built"""
    try:
        return entry_models[name]()
    except Exception as error:
        health_log.error(f"Entry model {name!r} couldn't be built", exc_info=error)
        problems.append(f"ENTRY_MODEL {name!r} couldn't be built ({type(error).__name__}: {error}); using "
                        f"{PassAll.NAME!r}")
        return PassAll()

def unknown_priority_names(priority: tuple, runnable: dict) -> list:
    """Return the STRATEGY_PRIORITY names no runnable strategy has (they're ignored when ordering buys)

    Parameters:
        priority (tuple): AppSettings.strategy_priority
        runnable (dict): {name: Strategy} from load_strategies

    Returns:
        The unknown names, in priority order
    """
    return [name for name in priority if name not in runnable]
