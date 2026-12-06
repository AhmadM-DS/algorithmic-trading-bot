"""
test_monitoring_restarts.py
Unit tests for monitoring's restart_reason (MON-11 basic, 6.5 D5): why a process is starting again
"""

#Standard Library
from datetime import datetime, timezone

#Third Party Libraries
import pytest

#Local Imports
from monitoring import RestartReason, read_restart_reason, restart_reason
from storage.events import LifecycleEvent

COMMIT = "b" * 40
OLD_COMMIT = "a" * 40

def event(event_id: int, details: str | None, git_commit: str | None = None) -> LifecycleEvent:
    """Return one lifecycle row with a fixed time"""
    return LifecycleEvent(event_id=event_id, occurred_at=datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc),
                          details=details, git_commit=git_commit)

def started(event_id: int = 1, commit: str | None = COMMIT) -> LifecycleEvent:
    """Return a bot_started row as start_process writes it"""
    return event(event_id, "started on dev (paper)", commit)

def test_no_earlier_start_is_a_first_start():
    """Call it a first start when the process has never started before"""

    reason = restart_reason({}, COMMIT, last_heartbeat=None)

    assert reason == RestartReason("first_start", "first start")

def test_changed_commit_is_a_deploy():
    """Call it a deploy when the commit differs from the last start's, naming both"""
    events = {"bot_started": started(commit=OLD_COMMIT), "bot_stopped": event(2, "SIGINT")}

    reason = restart_reason(events, COMMIT, last_heartbeat=None)

    assert reason == RestartReason("deploy", "deploy (aaaaaaaaaaaa → bbbbbbbbbbbb)")

def test_stop_after_the_last_start_is_a_clean_stop():
    """Call it a clean stop, with what asked for it, when a stop row came after the last start"""
    events = {"bot_started": started(event_id=2), "bot_stopped": event(3, "SIGTERM"),
              "bot_crashed": event(1, "RuntimeError: old")}

    reason = restart_reason(events, COMMIT, last_heartbeat=None)

    assert reason == RestartReason("clean_stop", "clean stop (SIGTERM)")

def test_stop_and_crash_before_the_last_start_are_ignored():
    """Call it unknown when the only stop and crash rows belong to an earlier run"""
    events = {"bot_started": started(event_id=3), "bot_stopped": event(2, "SIGINT"),
              "bot_crashed": event(1, "RuntimeError: old")}

    reason = restart_reason(events, COMMIT, last_heartbeat=None)

    assert reason.kind == "unknown"

def test_crash_after_the_last_start_is_a_crash_with_its_error():
    """Call it a crash, with the error, when the newest row after the last start is a crash"""
    events = {"bot_started": started(event_id=1), "bot_stopped": event(2, "SIGINT"),
              "bot_crashed": event(3, "RuntimeError: boom")}

    reason = restart_reason(events, COMMIT, last_heartbeat=None)

    assert reason == RestartReason("crash", "crash: RuntimeError: boom")

def test_no_stop_record_is_unknown_with_the_last_heartbeat_in_new_york_time():
    """Call it unknown when nothing came after the last start, saying when the process last beat (ET)"""
    events = {"bot_started": started(event_id=2), "bot_stopped": event(1, "SIGINT")}

    reason = restart_reason(events, COMMIT, last_heartbeat=datetime(2026, 12, 7, 15, 31, tzinfo=timezone.utc))

    assert reason == RestartReason("unknown", "unknown: no stop record (killed, power loss or sleep), last heartbeat "
                                              "Mon Dec 7 10:31 ET")

def test_no_stop_record_and_no_heartbeat_says_so():
    """Say no heartbeat was saved when the process never beat"""
    events = {"bot_started": started()}

    reason = restart_reason(events, COMMIT, last_heartbeat=None)

    assert reason == RestartReason("unknown", "unknown: no stop record (killed, power loss or sleep), no heartbeat "
                                              "saved")

def test_rows_that_couldnt_be_read_give_unknown():
    """Call it unknown when the start and stop rows couldn't be read"""

    reason = restart_reason(None, COMMIT, last_heartbeat=None)

    assert reason == RestartReason("unknown", "unknown: couldn't read the last start and stop records")

@pytest.mark.parametrize("start_commit, commit, text", [
    (None, COMMIT, "unknown: commit unreadable (last start unreadable, now bbbbbbbbbbbb)"),
    (COMMIT, "unknown", "unknown: commit unreadable (last start bbbbbbbbbbbb, now unknown)"),
])
def test_unreadable_commit_gives_unknown_naming_both(start_commit, commit, text):
    """Call it unknown when either commit can't be read, since a deploy can't be told from a restart"""
    events = {"bot_started": started(commit=start_commit), "bot_stopped": event(2, "SIGINT")}

    reason = restart_reason(events, commit, last_heartbeat=None)

    assert reason == RestartReason("unknown", text)

@pytest.mark.parametrize("ending, text", [("bot_stopped", "clean stop (no reason given)"),
                                          ("bot_crashed", "crash: no details")])
def test_stop_or_crash_without_details_says_so(ending, text):
    """Name the missing reason or error instead of leaving it blank"""
    events = {"bot_started": started(event_id=1), ending: event(2, None)}

    reason = restart_reason(events, COMMIT, last_heartbeat=None)

    assert reason.text == text

def test_malformed_row_gives_unknown_instead_of_raising():
    """Return unknown, never raise, when a row isn't what the reader returns"""
    events = {"bot_started": started(), "bot_stopped": None}

    reason = restart_reason(events, COMMIT, last_heartbeat=None)

    assert reason.kind == "unknown"

class BrokenConnection:
    """A connection whose every query raises, as when the database drops mid-read"""

    def cursor(self):
        raise RuntimeError("connection lost")

def test_failed_read_of_the_restart_records_gives_unknown():
    """Return unknown, never raise, when the rows can't be read"""

    reason = read_restart_reason(BrokenConnection(), "bot", COMMIT)

    assert reason == RestartReason("unknown", "unknown: couldn't read the last start and stop records")
