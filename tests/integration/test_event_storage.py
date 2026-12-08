"""
test_event_storage.py
Integration tests for storage/events.py: the process and commit columns (migration 017) and last_lifecycle_events
(what the restart reason reads), run as the bot's role
"""

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from storage.events import insert_bot_event, last_digests, last_lifecycle_events, last_modes

COMMIT = "b" * 40

def test_lifecycle_events_are_the_newest_start_stop_and_crash_of_the_process(bot_conn):
    """Return the newest start, stop and crash row of one process, leaving out other processes and other events"""
    insert_bot_event(bot_conn, "bot_started", "started on dev (paper)", process="bot", git_commit="a" * 40)
    insert_bot_event(bot_conn, "bot_stopped", "SIGINT", process="bot")
    insert_bot_event(bot_conn, "bot_started", "started on dev (paper)", process="bot", git_commit=COMMIT)
    insert_bot_event(bot_conn, "bot_crashed", "RuntimeError: boom", process="bot")
    insert_bot_event(bot_conn, "bot_started", "started on dev (paper)", process="fill_stream", git_commit=COMMIT)
    insert_bot_event(bot_conn, "bot_stopped", "SIGTERM", process="fill_stream")
    insert_bot_event(bot_conn, "job_failed", "watchlist: down", process="bot")

    events = last_lifecycle_events(bot_conn, "bot")

    assert {event_type: event.details for event_type, event in events.items()} == {
        "bot_started": "started on dev (paper)", "bot_stopped": "SIGINT", "bot_crashed": "RuntimeError: boom"}
    assert events["bot_started"].git_commit == COMMIT
    assert events["bot_stopped"].event_id < events["bot_started"].event_id < events["bot_crashed"].event_id
    assert events["bot_started"].occurred_at.tzinfo is not None

def test_rows_without_a_process_are_left_out(bot_conn):
    """Leave out rows saved before 017 (no process), even when their details name the process"""
    insert_bot_event(bot_conn, "bot_started", "bot started on dev (paper) (commit aaaaaaaaaaaa)")

    events = last_lifecycle_events(bot_conn, "bot")

    assert events == {}

def test_lifecycle_events_are_empty_for_a_process_that_never_started(bot_conn):
    """Return nothing for a process with no start, stop or crash rows yet"""
    insert_bot_event(bot_conn, "bot_started", "started on dev (paper)", process="bot", git_commit=COMMIT)

    events = last_lifecycle_events(bot_conn, "fill_stream")

    assert events == {}

@pytest.mark.parametrize("process, git_commit", [("screener", None), ("bot", "unknown"), ("bot", "B" * 39),
                                                 ("bot", "g" * 40)])
def test_unknown_process_or_a_commit_that_isnt_a_hash_is_refused(bot_conn, process, git_commit):
    """Refuse a process other than bot, fill_stream and watchdog, and a commit that isn't 40 hex characters"""

    with pytest.raises(pyodbc.IntegrityError):
        insert_bot_event(bot_conn, "bot_started", "started on dev (paper)", process=process, git_commit=git_commit)

def test_last_digests_are_the_newest_detail_of_each_kind(bot_conn):
    """Return the newest digest_sent detail per kind (its first word), leaving out other events"""
    insert_bot_event(bot_conn, "digest_sent", "trades 2026-11-25 09:30-10:00 ET: day")
    insert_bot_event(bot_conn, "digest_sent", "shadowing 2026-11-25 09:30-10:00 ET: day")
    insert_bot_event(bot_conn, "digest_sent", "trades 2026-11-25 10:00-11:00 ET: day")
    insert_bot_event(bot_conn, "job_failed", "trades 2026-11-25 nothing")

    assert last_digests(bot_conn) == {"trades": "trades 2026-11-25 10:00-11:00 ET: day",
                                      "shadowing": "shadowing 2026-11-25 09:30-10:00 ET: day"}

def test_last_digests_are_empty_when_none_was_sent(bot_conn):
    """Return nothing before the first digest"""

    assert last_digests(bot_conn) == {}

def test_last_modes_are_the_newest_mode_changed_detail_of_each_strategy(bot_conn):
    """Return the newest mode_changed detail per strategy, leaving out rows with no strategy and other events"""
    momentum = bot_conn.execute(
        "INSERT INTO strategies (strategy, time_frame, default_holding_type, budget, mode) "
        "OUTPUT INSERTED.strategy_id VALUES ('momentum', '15Min', 'day', 0, 'live')").fetchone()[0]
    insert_bot_event(bot_conn, "mode_changed", "momentum: none -> shadow", momentum)
    insert_bot_event(bot_conn, "mode_changed", "momentum: shadow -> live", momentum)
    insert_bot_event(bot_conn, "mode_changed", "no strategy")
    insert_bot_event(bot_conn, "strategy_skipped", "momentum: broken", momentum)

    assert last_modes(bot_conn) == {momentum: "momentum: shadow -> live"}
