"""
test_app_settings.py
Unit tests for the startup settings check: every bad app-wide setting falls back to a safe value and is reported
"""

#Standard Library
from datetime import time

#Local Imports
from app.settings_check import FALLBACKS, check_app_settings, configured, unknown_priority_names
from config import constants
from config.constants import MARKET_DATA_PROFILES
from ml import ENTRY_MODELS, PassAll

GOOD = {"BUY_ORDER": "strategy_priority", "STRATEGY_PRIORITY": ["momentum", "ict"], "MARKET_DATA_PLAN": "live",
        "CYCLE_SECONDS": 30, "PREMARKET_JOB_TIME": "08:45", "NOTIFY_FAILED_REPORT_TIME": "16:30",
        "OVERRUN_ALERT_COUNT": 2, "CALENDAR_MARGIN_DAYS": 5, "ENTRY_MODEL": "pass_all"}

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
