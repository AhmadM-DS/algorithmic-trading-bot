"""
watchdog.py
The laptop watchdog: alerts critical once when a process's heartbeat is stale, and once when it's fresh again
"""

#Standard Library
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

#Local Imports
import credentials
from app import (Reporter, check_watchdog_settings, configured, enter_environment, record_event, report_crash,
                 utc_now)
from config.constants import DISCORD_ROUTES, MARKET_TIME_ZONE, PROCESSES
from errors import UNREADABLE_ERRORS
from logger import LOG_DIR, health_log, install_excepthook
from monitoring import last_heartbeats
from notifications import configure as configure_notifications
from notifications import send
from storage.connections import get_connection
from storage.events import SETTINGS_PROBLEM

PROCESS = "watchdog"
NEW_YORK = ZoneInfo(MARKET_TIME_ZONE)
DATABASE = "database"
SETTINGS = "settings"
CRASH = "crash"
OPEN, CLOSED = "open", "closed"

class WatchdogLog:
    """The watchdog's memory between runs: one appended JSON line per alert sent ({"day", "key", "state", "at"})

    A file that can't be read or written is logged, never raised: the checks still run.
    """

    def __init__(self, path: Path = LOG_DIR / "watchdog.log"):
        self.path = Path(path)

    def open_keys(self, day: date) -> set:
        """Return the keys alerted and not yet recovered on this New York day; a bad line is skipped and logged

        Parameters:
            day (date): Today in New York; earlier days' lines don't count, so each day starts fresh

        Returns:
            A set of keys ("bot", "fill_stream", "database", "settings", "crash"); empty when the file can't be read
        """
        keys = set()
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace") if self.path.exists() else ""
        except OSError as error:
            health_log.error(f"Couldn't read the watchdog log {self.path} ({type(error).__name__}: {error}); "
                             "alerts still open are sent again")
            return keys
        for number, line in enumerate(text.splitlines(), start=1):
            try:
                entry = json.loads(line)
                if entry["day"] != day.isoformat():
                    continue
                key, state = entry["key"], entry["state"]
            except UNREADABLE_ERRORS as error:
                health_log.warning(f"Watchdog log line {number} can't be read ({type(error).__name__}); skipped")
                continue
            if state == OPEN:
                keys.add(key)
            else:
                keys.discard(key)
        return keys

    def record(self, day: date, key: str, state: str, at: datetime):
        """Append one change: key opened (alerted) or closed (recovered) on day

        A failed write is only logged; the alert goes out again next run.

        Parameters:
            day (date): Today in New York
            key (str): What changed, e.g. "bot"
            state (str): OPEN or CLOSED
            at (datetime): When it changed, timezone-aware
        """
        line = json.dumps({"day": day.isoformat(), "key": key, "state": state, "at": at.isoformat()}) + "\n"
        try:
            self._append(line)
        except OSError as error:
            health_log.error(f"Couldn't write the watchdog log {self.path} ({type(error).__name__}: {error}); the "
                             f"{key} alert goes out again next run")

    def _append(self, line: str):
        """Append one line to the file"""
        with self.path.open("a", encoding="utf-8") as file:
            file.write(line)

def _et(moment: datetime) -> str:
    """Return a time as HH:MM ET"""
    return f"{moment.astimezone(NEW_YORK):%H:%M} ET"

def _process_check(process: str, newest: datetime | None, now: datetime, stale_minutes: int) -> tuple:
    """Return (the alert when the process's heartbeat is stale, else None; the recovery message)"""
    back = f"Noctis {process} heartbeat is fresh again: last one at {_et(newest) if newest else 'unknown'}."
    if newest is None:
        return f"Noctis {process} heartbeat is stale: none saved yet. Is it stopped or stuck?", back
    if now - newest > timedelta(minutes=stale_minutes):
        return (f"Noctis {process} heartbeat is stale: last one at {_et(newest)}, more than {stale_minutes} minutes "
                f"ago. Is it stopped or stuck?"), back
    return None, back

def in_window(now: datetime, settings) -> bool:
    """Check whether now is a weekday between WATCHDOG_START and WATCHDOG_END (both included), New York time

    Parameters:
        now (datetime): The time now, timezone-aware
        settings (WatchdogSettings): From check_watchdog_settings

    Returns:
        True inside the window
    """
    local = now.astimezone(NEW_YORK)
    return local.weekday() < 5 and settings.start <= local.time().replace(second=0, microsecond=0) <= settings.end

def watch(now: datetime, settings, *, read_heartbeats, log: WatchdogLog, notify, problems=(),
          save_problems=lambda problems: None):
    """Check each process's newest heartbeat once and alert critical on a change

    A change is written to the log only after its alert was posted, so a failed post is sent again at the next check.
    A check that runs closes an open crash alert.

    Parameters:
        now (datetime): The time now, timezone-aware
        settings (WatchdogSettings): From check_watchdog_settings
        read_heartbeats (callable): Returns {process: newest heartbeat time}; raises when the database can't be read
        log (WatchdogLog): What was alerted today
        notify (callable): Sends (kind, message) and returns True when posted
        problems (iterable): The watchdog's own setting and routing problems, alerted on change too
        save_problems (callable): Saves the problems in bot_events when their alert first goes out
    """
    today = now.astimezone(NEW_YORK).date()
    open_keys = log.open_keys(today)
    problems = list(problems)
    problem_text = "The watchdog's settings have problems; it runs with safe values:\n- " + "\n- ".join(problems)
    checks = {CRASH: (None, "The watchdog runs again."),
              SETTINGS: (problem_text if problems else None, "The watchdog's settings are good again.")}
    try:
        beats = read_heartbeats()
    except Exception as error:
        checks[DATABASE] = (f"The watchdog can't read the database ({type(error).__name__}: {error}); it can't tell "
                            f"whether Noctis is running.", None)
    else:
        checks[DATABASE] = (None, "The watchdog can read the database again.")
        for process in PROCESSES:
            checks[process] = _process_check(process, beats.get(process), now, settings.stale_minutes)
    for key, (broken, back) in checks.items():
        if broken is not None and key not in open_keys:
            if notify("critical", broken):
                log.record(today, key, OPEN, now)
                if key == SETTINGS:
                    save_problems(problems)
        elif broken is None and key in open_keys:
            if notify("critical", back):
                log.record(today, key, CLOSED, now)

def _read_heartbeats() -> dict:
    """Return each process's newest heartbeat from the database"""
    conn = get_connection()
    try:
        return last_heartbeats(conn)
    finally:
        conn.close()

def save_problems(problems: list, connect=get_connection):
    """Save each problem as a settings_problem row under the watchdog; a failure is only logged

    Parameters:
        problems (list): The setting and routing problems
        connect (callable): Opens a database connection, like get_connection
    """
    for problem in problems:
        record_event(Reporter(connect=connect), SETTINGS_PROBLEM, problem, process=PROCESS)

def run(argv: list, *, now=utc_now, raw: dict | None = None, enter=enter_environment,
        configure=configure_notifications, read=_read_heartbeats, notify=send, log: WatchdogLog | None = None,
        save_problems=save_problems) -> int:
    """Run one check: outside the window exit at once, touching nothing; inside it enter the environment, then watch

    An identity problem exits with 78. Discord is set up without a failed-message file.

    Parameters:
        argv (list): The command-line arguments after the program name (--env dev|test|prod)
        now (callable): The clock
        raw (dict | None): The settings to check; None reads constants.py
        enter (callable): Enters the environment, like enter_environment
        configure (callable): Sets up Discord, like notifications.configure
        read (callable): Reads the newest heartbeats
        notify (callable): Sends (kind, message), True when posted
        log (WatchdogLog | None): Where the alerts are remembered; logs/watchdog.log by default
        save_problems (callable): Saves the setting and routing problems in bot_events

    Returns:
        The exit code, 0
    """
    settings, problems = check_watchdog_settings(configured() if raw is None else raw)
    moment = now()
    if not in_window(moment, settings):
        return 0
    env = enter(PROCESS, argv)
    problems += configure(env.discord, credentials.get("DISCORD_BOT_TOKEN"), DISCORD_ROUTES, process=PROCESS,
                          save_failed=False)
    for problem in problems:
        health_log.warning(f"Watchdog setting problem: {problem}")
    watch(moment, settings, read_heartbeats=read, log=log or WatchdogLog(), notify=notify, problems=problems,
          save_problems=save_problems)
    return 0

def main(argv=None, *, run_check=run, now=utc_now, log: WatchdogLog | None = None, report=report_crash) -> int:
    """Run one check; a crash is reported (alert and bot_crashed row) once a day until a check runs again

    Parameters:
        argv (list | None): The command-line arguments; None reads sys.argv
        run_check (callable): Runs one check, like run
        now (callable): The clock
        log (WatchdogLog | None): Where the open crash alert is remembered; logs/watchdog.log by default
        report (callable): Reports a crash, like report_crash

    Returns:
        The exit code
    """
    install_excepthook()
    try:
        return run_check(sys.argv[1:] if argv is None else argv)
    except Exception as error:
        log = log or WatchdogLog()
        moment = now()
        today = moment.astimezone(NEW_YORK).date()
        if CRASH in log.open_keys(today):
            health_log.error(f"Watchdog crashed again (already reported today): {type(error).__name__}: {error}",
                             exc_info=error)
        else:
            report(PROCESS, error)
            log.record(today, CRASH, OPEN, moment)
        raise

if __name__ == "__main__":
    sys.exit(main())
