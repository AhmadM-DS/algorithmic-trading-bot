"""
app
Run a Noctis process: check the settings, start up, then tick on the schedule until asked to stop
"""

#Local Imports
from app.settings_check import AppSettings, check_app_settings, configured
from app.startup import build_strategies, read_git_commit, report_crash, run_bot, start_process
from app.state import BotState, Services
