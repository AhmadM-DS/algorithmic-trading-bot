"""
restarts.py
Why a process is starting again (MON-11 basic), from its last start, stop and crash rows
"""

#Standard Library
from dataclasses import dataclass
import re
from zoneinfo import ZoneInfo

#Local Imports
from config.constants import MARKET_TIME_ZONE
from logger import health_log
from storage.events import BOT_STARTED, BOT_STOPPED, last_lifecycle_events
from storage.health import last_heartbeats

NEW_YORK = ZoneInfo(MARKET_TIME_ZONE)
SHORT_COMMIT = 12
COMMIT_FORMAT = re.compile(r"[0-9a-f]{40}")

@dataclass(frozen=True)
class RestartReason:
    """What kind of restart this is (first_start, deploy, clean_stop, crash or unknown) and a readable line"""
    kind: str
    text: str

def restart_reason(events: dict | None, git_commit: str, last_heartbeat) -> RestartReason:
    """Return why the process is starting: the first rule that fits

    Parameters:
        events (dict | None): last_lifecycle_events for this process; None when they couldn't be read
        git_commit (str): The commit running now (40 characters, or "unknown")
        last_heartbeat (datetime | None): The process's newest heartbeat, timezone-aware

    Returns:
        A RestartReason; never raises (anything unexpected is logged and gives unknown)
    """
    if events is None:
        return RestartReason("unknown", "unknown: couldn't read the last start and stop records")
    try:
        return _reason(events, git_commit, last_heartbeat)
    except Exception as error:
        health_log.warning("Couldn't work out the restart reason; saved as unknown", exc_info=error)
        return RestartReason("unknown", f"unknown: couldn't read the last start and stop records "
                                        f"({type(error).__name__})")

def _reason(events: dict, git_commit: str, last_heartbeat) -> RestartReason:
    """Return the first rule that fits (restart_reason without its guard)"""
    if BOT_STARTED not in events:
        return RestartReason("first_start", "first start")
    previous = events[BOT_STARTED].git_commit
    if previous is None or not COMMIT_FORMAT.fullmatch(git_commit):
        return RestartReason("unknown", f"unknown: commit unreadable (last start "
                                        f"{previous[:SHORT_COMMIT] if previous else 'unreadable'}, "
                                        f"now {git_commit[:SHORT_COMMIT]})")
    if previous != git_commit:
        return RestartReason("deploy", f"deploy ({previous[:SHORT_COMMIT]} → {git_commit[:SHORT_COMMIT]})")
    ending = _ending(events)
    if ending == BOT_STOPPED:
        return RestartReason("clean_stop", f"clean stop ({events[ending].details or 'no reason given'})")
    if ending is not None:
        return RestartReason("crash", f"crash: {events[ending].details or 'no details'}")
    return RestartReason("unknown", f"unknown: no stop record (killed, power loss or sleep), "
                                    f"{_heartbeat_text(last_heartbeat)}")

def _heartbeat_text(last_heartbeat) -> str:
    """Return when the process last beat, in New York time, or that it never did"""
    if last_heartbeat is None:
        return "no heartbeat saved"
    local = last_heartbeat.astimezone(NEW_YORK)
    return f"last heartbeat {local:%a %b} {local.day} {local:%H:%M} ET"

def _ending(events: dict) -> str | None:
    """Return the type of the newest stop or crash after the last start, or None when there's none"""
    start_id = events[BOT_STARTED].event_id
    after = [(event.event_id, event_type) for event_type, event in events.items()
             if event_type != BOT_STARTED and event.event_id > start_id]
    return max(after)[1] if after else None

def read_restart_reason(conn, process: str, git_commit: str) -> RestartReason:
    """Read the process's last start, stop and crash rows and its last heartbeat, then return why it's starting;
    run before this start's bot_started row is saved

    Parameters:
        conn (Connection): An open database connection
        process (str): One of PROCESSES
        git_commit (str): The commit running now

    Returns:
        A RestartReason; a failed read gives unknown, never raises
    """
    try:
        events = last_lifecycle_events(conn, process)
        last_heartbeat = last_heartbeats(conn).get(process)
    except Exception as error:
        health_log.warning(f"Couldn't read the {process} restart records", exc_info=error)
        return restart_reason(None, git_commit, None)
    return restart_reason(events, git_commit, last_heartbeat)
