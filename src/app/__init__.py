"""
app
Run a Noctis process: boot it (its environment, secrets and startup record), check the settings, then tick on the
schedule until asked to stop
"""

#Local Imports
from app.boot import Booted, boot, missing_secret_problems, process_secrets, secrets_for, wait_for_secrets
from app.clock import utc_now
from app.environment import Environment, IdentityError, enter_environment, load_environment
from app.jobs import record_event
from app.loop import StopFlag, install_stop_handlers
from app.settings_check import (AppSettings, WatchdogSettings, check_app_settings, check_watchdog_settings,
                                configured)
from app.startup import (Reporter, build_strategies, read_git_commit, report_crash, run_bot, start_process,
                         stop_process)
from app.state import BotState, Services
from app.stream_upkeep import StreamUpkeep
