"""
app
Run a Noctis process: boot it (its environment, secrets and startup record), check the settings, then tick on the
schedule until asked to stop
"""

#Local Imports
from app.boot import Booted, boot, missing_secret_problems, process_secrets, secrets_for, wait_for_secrets
from app.environment import Environment, IdentityError, enter_environment, load_environment
from app.loop import StopFlag, install_stop_handlers
from app.settings_check import AppSettings, check_app_settings, configured
from app.startup import build_strategies, read_git_commit, report_crash, run_bot, start_process, stop_process
from app.state import BotState, Services
