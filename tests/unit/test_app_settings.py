"""
test_app_settings.py
Unit tests for the startup settings check: every bad app-wide setting falls back to a safe value and is reported
"""

#Standard Library
from datetime import time

#Local Imports
from app.settings_check import (FALLBACKS, check_app_settings, check_watchdog_settings, configured,
                                unknown_priority_names)
from config import constants
from config.constants import MARKET_DATA_PROFILES
from ml import ENTRY_MODELS, PassAll

GOOD = {"BUY_ORDER": "strategy_priority", "STRATEGY_PRIORITY": ["momentum", "ict"], "MARKET_DATA_PLAN": "live",
        "CYCLE_SECONDS": 30, "PREMARKET_JOB_TIME": "08:45", "NOTIFY_FAILED_REPORT_TIME": "16:30",
        "OVERRUN_ALERT_COUNT": 2, "CALENDAR_MARGIN_DAYS": 5, "ENTRY_MODEL": "pass_all", "HEALTH_ROLLUP_TIME": "02:30",
        "HEALTH_RAW_DAYS": 7, "DB_FULL_ALERT_PCT": 90, "DB_FULL_CLEAR_PCT": 85, "HEALTH_QUERY_SECONDS": 20,
        "ORDERS_PROBE_SECONDS": 3, "DIGEST_MINUTES": 30, "SUMMARY_LATEST_TIME": "18:30"}

def with_value(name, value) -> dict:
    """GOOD with one setting changed"""
    return {**GOOD, name: value}

def test_good_settings_are_kept_with_no_problems():
    """Keep every value as set and report nothing when the settings are good"""

    settings, problems = check_app_settings(GOOD)

    assert problems == []
    assert (settings.buy_order, settings.strategy_priority, settings.market_data_plan, settings.cycle_seconds,
            settings.premarket_job_time, settings.failed_report_time, settings.overrun_alert_count,
            settings.calendar_margin_days) == ("strategy_priority", ("momentum", "ict"), "live", 30, time(8, 45),
                                               time(16, 30), 2, 5)

def test_profile_is_the_chosen_plans():
    """Hand back the profile of the plan that's used, so the cycle and the saved rows agree"""

    settings, _ = check_app_settings(GOOD)

    assert settings.profile == MARKET_DATA_PROFILES["live"]

def test_unknown_buy_order_falls_back_to_the_first_rule():
    """Use the first known rule for a BUY_ORDER with no sorting rule, and say what was wrong"""

    settings, problems = check_app_settings(with_value("BUY_ORDER", "probability"))

    assert settings.buy_order == "strategy_priority"
    assert problems == ["BUY_ORDER 'probability' isn't one of ['strategy_priority']; using 'strategy_priority'"]

def test_unknown_market_data_plan_falls_back_to_delayed():
    """Use the delayed plan (works on any subscription) for an unknown MARKET_DATA_PLAN"""

    settings, problems = check_app_settings(with_value("MARKET_DATA_PLAN", "sip_pro"))

    assert (settings.market_data_plan, settings.profile) == ("delayed", MARKET_DATA_PROFILES["delayed"])
    assert len(problems) == 1 and problems[0].startswith("MARKET_DATA_PLAN 'sip_pro' isn't one of")

def test_cycle_seconds_not_above_zero_falls_back():
    """Use the default for a CYCLE_SECONDS of 0, a negative number, a bool or text"""

    results = [check_app_settings(with_value("CYCLE_SECONDS", value)) for value in (0, -5, True, "60")]

    assert [settings.cycle_seconds for settings, _ in results] == [FALLBACKS["CYCLE_SECONDS"]] * 4
    assert all(len(problems) == 1 and problems[0].startswith("CYCLE_SECONDS ") for _, problems in results)

def test_schedule_time_that_wont_parse_falls_back():
    """Use the default for a schedule time that isn't HH:MM"""

    settings, problems = check_app_settings(with_value("PREMARKET_JOB_TIME", "9am"))

    assert settings.premarket_job_time == time(9, 0)
    assert problems == ["PREMARKET_JOB_TIME '9am' isn't a time as HH:MM; using '09:00'"]

def test_failed_report_time_that_isnt_text_falls_back():
    """Use the default for a NOTIFY_FAILED_REPORT_TIME that isn't text"""

    settings, problems = check_app_settings(with_value("NOTIFY_FAILED_REPORT_TIME", 1630))

    assert settings.failed_report_time == time(16, 30)
    assert problems == ["NOTIFY_FAILED_REPORT_TIME 1630 isn't a time as HH:MM; using '16:30'"]

def test_overrun_count_and_calendar_margin_fall_back_when_out_of_range():
    """Use the defaults for an overrun count below 1 and a negative calendar margin"""

    settings, problems = check_app_settings({**GOOD, "OVERRUN_ALERT_COUNT": 0, "CALENDAR_MARGIN_DAYS": -1})

    assert (settings.overrun_alert_count, settings.calendar_margin_days) == (3, 10)
    assert [problem.split(" ")[0] for problem in problems] == ["OVERRUN_ALERT_COUNT", "CALENDAR_MARGIN_DAYS"]

def test_health_settings_are_kept_when_good():
    """Keep the rollup time, raw-row days and database-full percentage as set"""

    settings, problems = check_app_settings(GOOD)

    assert (settings.health_rollup_time, settings.health_raw_days, settings.db_full_alert_pct,
            settings.db_full_clear_pct, settings.health_query_seconds, problems) == (time(2, 30), 7, 90, 85, 20, [])

def test_orders_probe_seconds_is_kept_when_good():
    """Keep ORDERS_PROBE_SECONDS as set"""

    settings, problems = check_app_settings(GOOD)

    assert (settings.orders_probe_seconds, problems) == (3, [])

def test_orders_probe_seconds_at_its_bounds_is_kept():
    """Keep an ORDERS_PROBE_SECONDS of 1 and of 15, the least and most allowed"""

    results = [check_app_settings(with_value("ORDERS_PROBE_SECONDS", value)) for value in (1, 15)]

    assert [(settings.orders_probe_seconds, problems) for settings, problems in results] == [(1, []), (15, [])]

def test_orders_probe_seconds_outside_one_to_fifteen_falls_back():
    """Use the default for an ORDERS_PROBE_SECONDS of 0, 16 (a slow probe would hold up the next cycle's exits), a
    bool or text, and say what was wrong"""

    results = [check_app_settings(with_value("ORDERS_PROBE_SECONDS", value)) for value in (0, 16, True, "5")]

    assert [settings.orders_probe_seconds for settings, _ in results] == [FALLBACKS["ORDERS_PROBE_SECONDS"]] * 4
    assert all(len(problems) == 1 and problems[0].startswith("ORDERS_PROBE_SECONDS ") for _, problems in results)

def test_digest_settings_are_kept_when_good():
    """Keep DIGEST_MINUTES and SUMMARY_LATEST_TIME as set"""

    settings, problems = check_app_settings(GOOD)

    assert (settings.digest_minutes, settings.summary_latest_time, problems) == (30, time(18, 30), [])

def test_digest_minutes_that_split_a_day_evenly_are_kept():
    """Keep a DIGEST_MINUTES of 5 (the least), 15, 120 and 1440, each splitting a day into whole windows"""

    results = [check_app_settings(with_value("DIGEST_MINUTES", value)) for value in (5, 15, 120, 1440)]

    assert [(settings.digest_minutes, problems) for settings, problems in results] == [
        (5, []), (15, []), (120, []), (1440, [])]

def test_digest_minutes_that_dont_split_a_day_evenly_fall_back():
    """Use the default for a DIGEST_MINUTES under 5, one that leaves a part window (7, 50), a bool or text, and say
    what was wrong"""

    results = [check_app_settings(with_value("DIGEST_MINUTES", value)) for value in (4, 0, 7, 50, True, "60")]

    assert [settings.digest_minutes for settings, _ in results] == [FALLBACKS["DIGEST_MINUTES"]] * 6
    assert all(len(problems) == 1 and problems[0].startswith("DIGEST_MINUTES ") for _, problems in results)

def test_summary_latest_time_that_wont_parse_falls_back():
    """Use 18:00 for a SUMMARY_LATEST_TIME that isn't a time as HH:MM"""

    settings, problems = check_app_settings(with_value("SUMMARY_LATEST_TIME", "6pm"))

    assert settings.summary_latest_time == time(18, 0)
    assert len(problems) == 1 and problems[0].startswith("SUMMARY_LATEST_TIME ")

def test_health_settings_fall_back_when_bad():
    """Use the defaults for a rollup time that won't parse, raw-row days below 1 and a percentage outside 1-100"""

    results = [check_app_settings({**GOOD, "DB_FULL_CLEAR_PCT": 70, "HEALTH_ROLLUP_TIME": rollup,
                                   "HEALTH_RAW_DAYS": days, "DB_FULL_ALERT_PCT": pct})
               for rollup, days, pct in (("2am", 0, 0), (230, -1, 101), ("02:30", True, "80"), ("02:30", 7, True))]

    assert [(settings.health_rollup_time, settings.health_raw_days, settings.db_full_alert_pct)
            for settings, _ in results] == [(time(2, 0), 14, 80), (time(2, 0), 14, 80), (time(2, 30), 14, 80),
                                            (time(2, 30), 7, 80)]
    assert [[problem.split(" ")[0] for problem in problems] for _, problems in results] == [
        ["HEALTH_ROLLUP_TIME", "HEALTH_RAW_DAYS", "DB_FULL_ALERT_PCT"],
        ["HEALTH_ROLLUP_TIME", "HEALTH_RAW_DAYS", "DB_FULL_ALERT_PCT"], ["HEALTH_RAW_DAYS", "DB_FULL_ALERT_PCT"],
        ["DB_FULL_ALERT_PCT"]]

def test_database_clear_level_and_query_seconds_fall_back_when_bad():
    """Use the defaults for a clear level outside 0-100 or not a number, and query seconds below 1 or not whole"""

    results = [check_app_settings({**GOOD, "DB_FULL_CLEAR_PCT": clear, "HEALTH_QUERY_SECONDS": seconds})
               for clear, seconds in ((0, 0), ("75", 1.5), (True, True))]

    assert [(settings.db_full_clear_pct, settings.health_query_seconds) for settings, _ in results] == [(75, 10)] * 3
    assert [[problem.split(" ")[0] for problem in problems] for _, problems in results] == [
        ["DB_FULL_CLEAR_PCT", "HEALTH_QUERY_SECONDS"]] * 3

def test_database_clear_level_not_below_the_alert_level_falls_back_on_both():
    """Use the default alert and clear levels when the clear level isn't below the alert level"""

    settings, problems = check_app_settings({**GOOD, "DB_FULL_ALERT_PCT": 80, "DB_FULL_CLEAR_PCT": 80})

    assert (settings.db_full_alert_pct, settings.db_full_clear_pct) == (80, 75)
    assert problems == ["DB_FULL_CLEAR_PCT 80 isn't below DB_FULL_ALERT_PCT 80; using 80 and 75"]

def test_calendar_margin_of_zero_is_allowed():
    """Accept a calendar margin of 0 days"""

    settings, problems = check_app_settings(with_value("CALENDAR_MARGIN_DAYS", 0))

    assert (settings.calendar_margin_days, problems) == (0, [])

def test_priority_drops_repeats_and_names_that_arent_text():
    """Keep the first copy of a repeated name and drop entries that aren't text, reporting both"""

    settings, problems = check_app_settings(with_value("STRATEGY_PRIORITY", ["ict", 7, "momentum", "ict"]))

    assert settings.strategy_priority == ("ict", "momentum")
    assert len(problems) == 2

def test_priority_that_isnt_a_list_is_emptied():
    """Use an empty priority (all strategies by name) when STRATEGY_PRIORITY isn't a list"""

    settings, problems = check_app_settings(with_value("STRATEGY_PRIORITY", "ict"))

    assert (settings.strategy_priority, len(problems)) == ((), 1)

def test_missing_setting_falls_back():
    """Use the default for a setting that isn't there at all"""
    raw = dict(GOOD)
    del raw["OVERRUN_ALERT_COUNT"]

    settings, problems = check_app_settings(raw)

    assert (settings.overrun_alert_count, len(problems)) == (3, 1)

def test_configured_settings_pass_the_check():
    """Keep constants.py's own values good, so a bad edit fails here before it reaches a startup"""

    _, problems = check_app_settings(configured())

    assert problems == []

def test_fallbacks_pass_the_check():
    """Keep every fallback value good itself"""

    _, problems = check_app_settings(dict(FALLBACKS))

    assert problems == []

def test_priority_names_with_no_runnable_strategy_are_listed():
    """List the priority names no runnable strategy has, in priority order"""

    assert unknown_priority_names(("ict", "gone", "momentum", "old"), {"ict": object(), "momentum": object()}) == [
        "gone", "old"]

def test_deleted_constant_falls_back_instead_of_crashing(monkeypatch):
    """Leave a setting deleted from constants.py out of configured(), so the check falls back and reports it"""
    monkeypatch.delattr(constants, "PREMARKET_JOB_TIME")

    settings, problems = check_app_settings(configured())

    assert settings.premarket_job_time == time(9, 0)
    assert problems == ["PREMARKET_JOB_TIME is missing; using '09:00'"]

def test_out_of_range_time_and_wrong_types_fall_back():
    """Fall back for a time like 25:00, a plan that isn't text, and counts given as a bool or text"""
    raw = {**GOOD, "PREMARKET_JOB_TIME": "25:00", "MARKET_DATA_PLAN": None, "OVERRUN_ALERT_COUNT": True,
           "CALENDAR_MARGIN_DAYS": "5"}

    settings, problems = check_app_settings(raw)

    assert (settings.premarket_job_time, settings.market_data_plan, settings.overrun_alert_count,
            settings.calendar_margin_days) == (time(9, 0), "delayed", 3, 10)
    assert [problem.split(" ")[0] for problem in problems] == ["MARKET_DATA_PLAN", "PREMARKET_JOB_TIME",
                                                             "OVERRUN_ALERT_COUNT", "CALENDAR_MARGIN_DAYS"]

def test_priority_given_as_a_tuple_is_kept():
    """Accept STRATEGY_PRIORITY as a tuple as well as a list"""

    settings, problems = check_app_settings(with_value("STRATEGY_PRIORITY", ("ict", "momentum")))

    assert (settings.strategy_priority, problems) == (("ict", "momentum"), [])

class Broken:
    """A model whose file can't be loaded"""
    NAME = "broken"
    VERSION = "1.0.0"

    def __init__(self):
        raise FileNotFoundError("models/broken.pkl")

def test_entry_model_setting_builds_the_named_model():
    """Build the entry model ENTRY_MODEL names once, at startup"""
    settings, problems = check_app_settings(GOOD)

    assert (settings.entry_model.NAME, type(settings.entry_model), problems) == ("pass_all", PassAll, [])

def test_unknown_entry_model_falls_back_to_pass_all():
    """Run with pass_all and report the problem when ENTRY_MODEL names no model"""
    settings, problems = check_app_settings(with_value("ENTRY_MODEL", "xgboost_v9"))

    assert (settings.entry_model.NAME, type(settings.entry_model)) == ("pass_all", PassAll)
    assert len(problems) == 1 and "ENTRY_MODEL" in problems[0] and "xgboost_v9" in problems[0]

def test_model_that_cant_be_built_falls_back_to_pass_all():
    """Never crash at startup: a model whose constructor raises is replaced by pass_all and reported"""
    models = {**ENTRY_MODELS, "broken": Broken}

    settings, problems = check_app_settings(with_value("ENTRY_MODEL", "broken"), entry_models=models)

    assert (settings.entry_model.NAME, type(settings.entry_model)) == ("pass_all", PassAll)
    assert len(problems) == 1 and "broken" in problems[0] and "FileNotFoundError" in problems[0]

WATCHDOG = {"WATCHDOG_START": "09:15", "WATCHDOG_END": "16:15", "WATCHDOG_STALE_MINUTES": 10}

def test_watchdog_settings_are_kept_when_good():
    """Keep the watchdog's window and staleness as set"""

    settings, problems = check_watchdog_settings(WATCHDOG)

    assert (settings.start, settings.end, settings.stale_minutes, problems) == (time(9, 15), time(16, 15), 10, [])

def test_bad_watchdog_settings_fall_back():
    """Use the defaults for times that won't parse and a staleness below 1 minute"""

    settings, problems = check_watchdog_settings({"WATCHDOG_START": "9am", "WATCHDOG_END": 1630,
                                                  "WATCHDOG_STALE_MINUTES": 0})

    assert (settings.start, settings.end, settings.stale_minutes) == (time(9, 0), time(16, 30), 5)
    assert [problem.split(" ")[0] for problem in problems] == ["WATCHDOG_START", "WATCHDOG_END",
                                                               "WATCHDOG_STALE_MINUTES"]

def test_watchdog_window_that_ends_before_it_starts_falls_back():
    """Use the default window when the start isn't before the end"""

    settings, problems = check_watchdog_settings({**WATCHDOG, "WATCHDOG_START": "17:00"})

    assert (settings.start, settings.end) == (time(9, 0), time(16, 30))
    assert problems == ["WATCHDOG_START 17:00 isn't before WATCHDOG_END 16:15; using '09:00' - '16:30'"]

def test_configured_watchdog_settings_pass_the_check():
    """Pass the check with the watchdog settings as constants.py has them"""

    _, problems = check_watchdog_settings(configured())

    assert problems == []
