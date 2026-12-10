"""
startup.py
Start a process (settings check, notifications, startup record, health reader), run the bot's startup steps and
loop, and record the stop; nothing here stops the bot on a bad setting or a failed step
"""

#Standard Library
from dataclasses import dataclass
from functools import partial
from pathlib import Path
import re
import subprocess
import time

#Local Imports
from app.clock import utc_now
from app.environment import Environment
from app.environment import entered as environment_entered
from app.jobs import record_event, tick, with_connection
from app.loop import Loop, StopFlag, install_stop_handlers
from app.settings_check import AppSettings, check_app_settings, configured
from app.state import BotState, Services
from config.constants import DISCORD_ROUTES
from logger import health_log, redact
from monitoring import EmptyReader, RestartReason, read_restart_reason, restart_reason
from monitoring import start as start_health_reader
from notifications import configure as configure_notifications
from notifications import send
from storage.connections import get_connection, to_db_time
from storage.events import BOT_CRASHED, BOT_STARTED, BOT_STOPPED, SETTINGS_PROBLEM, insert_bot_event

RESTART_REASON = "restart_reason"
NEEDS_A_LOOK = ("crash", "unknown")
CRASH_DETAILS_CHARS = 500
NOTIFICATIONS_PROBLEM = "notifications_problem"
STARTUP_STEP_FAILED = "startup_step_failed"
REPO_DIR = Path(__file__).resolve().parent.parent.parent
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
UNKNOWN_COMMIT = "unknown"
GIT_TIMEOUT_SECONDS = 10

def read_git_commit(run=subprocess.run, repo_dir: Path = REPO_DIR) -> str:
    """Return the checked-out commit, read once at startup and saved on every signal

    Parameters:
        run (callable): subprocess.run or a fake
        repo_dir (Path): The repository folder

    Returns:
        The 40-character hash, or "unknown" (logged) when git can't say
    """
    try:
        output = run(["git", "rev-parse", "HEAD"], cwd=repo_dir, capture_output=True, text=True, check=True,
                     timeout=GIT_TIMEOUT_SECONDS).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        health_log.warning(f"Couldn't read the git commit ({type(error).__name__}: {error}); saving {UNKNOWN_COMMIT!r}")
        return UNKNOWN_COMMIT
    if not COMMIT_PATTERN.fullmatch(output):
        health_log.warning(f"git rev-parse answered {output[:80]!r}, not a commit hash; saving {UNKNOWN_COMMIT!r}")
        return UNKNOWN_COMMIT
    return output

@dataclass(frozen=True)
class Reporter:
    """Where a process records bot_events rows and sends messages before its Services exist (e.g. while it waits
    for its Alpaca keys)"""
    connect: object = get_connection
    notify: object = send

def build_strategies(classes: list) -> tuple:
    """Build one instance of each strategy class; a class that raises is skipped and reported, never a crash

    Parameters:
        classes (list): strategies.ALL

    Returns:
        (instances, problems), problems a list of readable strings for start_process
    """
    instances, problems = [], []
    for strategy_class in classes:
        try:
            instances.append(strategy_class())
        except Exception as error:
            problems.append(f"Strategy class {strategy_class.__name__} couldn't be built "
                            f"({type(error).__name__}: {error}); it's skipped")
    return instances, problems

def start_process(process: str, env: Environment, *, token: str | None, git_commit: str, connect=get_connection,
                  notify=send, raw: dict | None = None, extra_problems=(), configure=configure_notifications,
                  start_monitor=start_health_reader, routes: dict = DISCORD_ROUTES) -> tuple:
    """Start one process the same way for the bot and the fill stream

    Checks the app-wide settings (bad ones fall back), configures notifications for the environment's Discord
    channels, alerts the settings and routing problems in one message, works out why the process restarted (MON-11),
    saves each problem, the restart reason and a bot_started row (with its commit) in bot_events under the process,
    sends the startup line to routine (MON-9; a crash or unknown restart to health too), and starts the health
    reader. A failure here is logged and alerted; it never stops the process.

    Parameters:
        process (str): One of PROCESSES ("bot", "fill_stream")
        env (Environment): From enter_environment; picks the Discord environment and names the start
        token (str | None): The Discord bot token
        git_commit (str): The checked-out commit
        connect (callable): Opens a database connection
        notify (callable): Sends (kind, message) like notifications.send
        raw (dict | None): The settings to check; None reads constants.py
        extra_problems (iterable): Problems found before this (a strategy class that couldn't be built, a missing
            secret, a secret left in the settings file)
        configure (callable): notifications.configure or a fake
        start_monitor (callable): monitoring.start or a fake
        routes (dict): DISCORD_ROUTES

    Returns:
        (AppSettings, the health reader; an EmptyReader when it couldn't start)
    """
    settings, problems = check_app_settings(configured() if raw is None else raw)
    problems = list(extra_problems) + problems
    try:
        routing = configure(env.discord, token, routes, process=process)
    except Exception as error:
        health_log.error("Configuring notifications failed", exc_info=error)
        routing = [f"notifications.configure failed: {type(error).__name__}: {error}"]
    for problem in problems:
        health_log.warning(f"Startup setting problem: {problem}")
    listed = problems + [f"Discord routing: {problem}" for problem in routing]
    if listed:
        notify("critical", "Startup found problems; bad settings use safe values and bad Discord routes are "
                           "skipped:\n- " + "\n- ".join(listed))
    reason = _record_start(process, env.label, git_commit, problems, routing, connect, notify)
    notify("routine", f"Noctis {process} started: {env.trading_mode.upper()} · {env.name} · data plan "
                      f"{settings.market_data_plan} · commit {git_commit[:12]} · restart: {reason.text}.")
    if reason.kind in NEEDS_A_LOOK:
        notify("health", f"Noctis {process} restart: {reason.text}.")
    try:
        reader = start_monitor(process)
    except Exception as error:
        health_log.error(f"The {process} health reader couldn't start: {type(error).__name__}: {error}",
                         exc_info=error)
        notify("health", f"The {process} health reader couldn't start ({type(error).__name__}: {error}); heartbeats "
                         "are saved without readings until it restarts.")
        reader = EmptyReader(process)
    return settings, reader

def report_crash(process: str, error: Exception, notify=partial(send, "critical"), connect=get_connection,
                 entered=environment_entered):
    """Alert an error that escaped a process's main(), then save a bot_crashed row (best effort) so the next start
    can say why it restarted; the caller re-raises

    Nothing is saved before the environment was entered: the identity checks hadn't approved its database yet.

    Parameters:
        process (str): One of PROCESSES
        error (Exception): What was raised
        notify (callable): Sends one critical message
        connect (callable): Opens a database connection
        entered (callable): Returns True once enter_environment approved this process's environment
    """
    health_log.critical(f"{process} stopped on an error outside the loop", exc_info=error)
    notify(f"Noctis {process} stopped on an error outside the loop: {type(error).__name__}: {error}. It isn't "
           "running; check the log and start it again.")
    if not entered():
        health_log.warning(f"The {process} crash not saved in bot_events: the environment wasn't entered yet")
        return
    details = redact(f"{type(error).__name__}: {error}")[:CRASH_DETAILS_CHARS]
    record_event(Reporter(connect=connect), BOT_CRASHED, details, process=process)

def _record_start(process, label, git_commit, problems, routing, connect, notify) -> RestartReason:
    """Work out why the process is starting, then save the startup's problems, the restart reason and its
    bot_started row in one commit, each under the process; alert (never raise) if that fails. The start keeps its
    commit only when git gave a real one

    Returns:
        The RestartReason (unknown when the database can't be reached)
    """
    reason = restart_reason(None, git_commit, None)
    try:
        conn = connect()
        try:
            reason = read_restart_reason(conn, process, git_commit)
            for problem in problems:
                insert_bot_event(conn, SETTINGS_PROBLEM, problem, process=process)
            for problem in routing:
                insert_bot_event(conn, NOTIFICATIONS_PROBLEM, problem, process=process)
            insert_bot_event(conn, RESTART_REASON, reason.text, process=process)
            insert_bot_event(conn, BOT_STARTED, f"started on {label}", process=process,
                             git_commit=git_commit if COMMIT_PATTERN.fullmatch(git_commit) else None)
            conn.commit()
        finally:
            conn.close()
    except Exception as error:
        health_log.error(f"Couldn't record the {process} startup in bot_events", exc_info=error)
        notify("critical", f"Couldn't record the {process} startup in bot_events: {type(error).__name__}: {error}. "
                           "It keeps going; the next steps try the database again.")
    return reason

def _startup_step(services: Services, key: str, broken: str, next_step: str, action):
    """Run one startup step once; a failure is logged, alerted and saved in bot_events, and startup goes on"""
    try:
        return action()
    except Exception as error:
        message = f"{broken}: {type(error).__name__}: {error}. {next_step}"
        health_log.error(f"Startup step {key} failed", exc_info=error)
        services.notify("critical", message)
        record_event(services, STARTUP_STEP_FAILED, f"{key}: {message}")
        return None

def run_startup(state: BotState, services: Services, now):
    """Run the one-time startup steps (APP-6): settle stuck orders, then catch up missed fills

    The strategies, calendar and watchlist load on the first tick and are retried each tick until they work; the
    risk snapshot and reconciliation are rebuilt in the first cycle. The fill catch-up takes naive UTC, as the
    database stores it.

    Parameters:
        state (BotState): What the bot remembers
        services (Services): Clients and functions
        now (datetime): The time now, timezone-aware
    """
    _startup_step(services, "settle", "Couldn't settle stuck orders at startup", "The first cycle tries again.",
                  lambda: with_connection(services, lambda conn: services.settle(conn, services.broker, now)))
    result = _startup_step(services, "catch_up", "Couldn't catch up on missed fills at startup",
                           "The fill stream catches up every minute.",
                           lambda: with_connection(services, lambda conn: services.catch_up(conn, services.broker,
                                                                                            to_db_time(now))))
    for kind, message, asset in getattr(result, "alerts", []):
        services.notify(kind, message, asset)

def stop_process(services: Services | Reporter, process: str, reason: str | None):
    """Record a clean stop in bot_events and say so in the routine channel

    Parameters:
        services (Services | Reporter): Where the connection and notify come from
        process (str): One of PROCESSES
        reason (str | None): What asked for the stop, e.g. "SIGINT"
    """
    record_event(services, BOT_STOPPED, reason, process=process)
    services.notify("routine", f"Noctis {process} stopped ({reason}).")
    health_log.info(f"{process} stopped ({reason})")

def run_bot(services: Services, settings: AppSettings, *, health_reader=None, stop: StopFlag | None = None,
            now=utc_now, sleep=time.sleep, install=install_stop_handlers) -> BotState:
    """Run the bot: stop handlers, startup steps, then one tick per CYCLE_SECONDS until asked to stop

    Parameters:
        services (Services): Clients and functions built in main.py
        settings (AppSettings): From start_process
        health_reader: From start_process, kept in BotState for the heartbeat
        stop (StopFlag | None): The stop flag; a new one if None
        now (callable): The clock
        sleep (callable): time.sleep or a fake
        install (callable): Installs the stop handlers on the flag

    Returns:
        The BotState as it was when the bot stopped
    """
    stop = stop or StopFlag()
    install(stop)
    state = BotState(settings=settings, health_reader=health_reader)
    run_startup(state, services, now())
    Loop(lambda moment: tick(state, services, moment), cycle_seconds=settings.cycle_seconds,
         overrun_alert_count=settings.overrun_alert_count, stop=stop, now=now, sleep=sleep,
         alert=lambda message: services.notify("critical", message)).run()
    stop_process(services, "bot", stop.reason)
    return state
