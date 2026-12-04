"""
settings_check.py
Check the app-wide settings once at startup: a bad one falls back to a safe value and is reported, never a crash
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import datetime, time

#Local Imports
from config import constants
from config.constants import MARKET_DATA_PROFILES
from engine.ordering import BUY_ORDERS
from logger import health_log
from ml import ENTRY_MODELS, PassAll

FALLBACKS = {"BUY_ORDER": BUY_ORDERS[0], "STRATEGY_PRIORITY": (), "MARKET_DATA_PLAN": "delayed", "CYCLE_SECONDS": 60,
             "PREMARKET_JOB_TIME": "09:00", "NOTIFY_FAILED_REPORT_TIME": "16:30", "OVERRUN_ALERT_COUNT": 3,
             "CALENDAR_MARGIN_DAYS": 10, "ENTRY_MODEL": PassAll.NAME}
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

    def pick(self, name: str, is_good, expected: str):
        """Return the setting when is_good accepts it, else its fallback (with the problem noted)"""
        if name not in self.raw:
            self.problems.append(f"{name} is missing; using {FALLBACKS[name]!r}")
            return FALLBACKS[name]
        value = self.raw[name]
        if is_good(value):
            return value
        self.problems.append(f"{name} {value!r} isn't {expected}; using {FALLBACKS[name]!r}")
        return FALLBACKS[name]

    def priority(self) -> tuple:
        """Return STRATEGY_PRIORITY without repeats or entries that aren't text, noting each one dropped"""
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
    records each problem in bot_events and alerts.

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
    settings = AppSettings(buy_order=buy_order, strategy_priority=priority, market_data_plan=plan,
                           profile=profiles[plan], cycle_seconds=cycle_seconds,
                           premarket_job_time=_parse_time(premarket), failed_report_time=_parse_time(report),
                           overrun_alert_count=overruns, calendar_margin_days=margin, entry_model=entry_model)
    return settings, check.problems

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
