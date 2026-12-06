"""
test_watchdog_events.py
Integration tests for the watchdog's bot_events rows, run as the bot's role
"""

#Local Imports
from app_samples import Connector, lifecycle
from watchdog import save_problems

DOWN = RuntimeError("database down")

def test_setting_problems_are_saved_under_the_watchdog(bot_conn):
    """Save each problem as a settings_problem row with process watchdog"""

    save_problems(["WATCHDOG_END 'late' isn't a time", "Unknown kind 'helth' in dev; skipped"],
                  connect=Connector(bot_conn))

    assert lifecycle(bot_conn, "settings_problem") == [("watchdog", None, "WATCHDOG_END 'late' isn't a time"),
                                                       ("watchdog", None, "Unknown kind 'helth' in dev; skipped")]

def test_problems_that_cant_be_saved_are_only_logged(bot_conn, caplog):
    """Log a save that fails, never raise: the alert already went out"""

    save_problems(["WATCHDOG_END 'late' isn't a time"], connect=Connector(bot_conn, errors=[DOWN]))

    assert lifecycle(bot_conn, "settings_problem") == []
    assert "database down" in caplog.text
