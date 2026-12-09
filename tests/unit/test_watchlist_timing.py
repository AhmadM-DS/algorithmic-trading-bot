"""
test_watchlist_timing.py
Unit tests for watchlist.due_run: which screener run is due now, from the runs' minutes after the open, the runs
already done, the retry wait and the last buy time (6.6 D1, D3)
"""

#Standard Library
from datetime import datetime, timedelta, timezone

#Local Imports
from watchlist import due_run

OPEN = datetime(2026, 12, 8, 14, 30, tzinfo=timezone.utc)
STOP = datetime(2026, 12, 8, 20, 30, tzinfo=timezone.utc)
RUNS = (0, 15)

def at(minutes):
    """The time this many minutes after the open"""
    return OPEN + timedelta(minutes=minutes)

def due(minutes, done=frozenset(), retry_at=None, runs=RUNS, stop_at=STOP):
    """due_run at this many minutes after the open"""
    return due_run(runs, done, OPEN, at(minutes), stop_at=stop_at, retry_at=retry_at)

def test_first_run_is_due_at_the_open():
    """Run the open's screen on the first open tick"""
    assert due(0) == 0

def test_nothing_due_between_runs():
    """Wait for the next run once the open's is done"""
    assert due(7, done={0}) is None

def test_second_run_is_due_at_its_minute():
    """Run the 15-minute screen once 15 minutes have passed"""
    assert due(15, done={0}) == 15

def test_nothing_due_after_the_last_run():
    """Screen no more once every run is done"""
    assert due(90, done={0, 15}) is None

def test_missed_runs_collapse_into_the_latest():
    """Do one screen, as the latest run passed, when a start after the open missed several"""
    assert due(40) == 15

def test_a_run_before_one_already_done_is_not_due():
    """Never go back to an earlier run once a later one is done"""
    assert due(40, done={15}) is None

def test_a_failed_run_waits_for_its_retry_time():
    """Wait until retry_at before screening again after a failed run"""
    assert (due(5, retry_at=at(15)), due(15, retry_at=at(15))) == (None, 15)

def test_nothing_due_from_the_last_buy_time():
    """Stop screening at the last buy time: a later screen can't lead to a buy"""
    assert due(20, done={0}, stop_at=at(20)) is None

def test_runs_out_of_order_still_pick_the_latest_passed():
    """Read the runs as a set of minutes, whatever order they're listed in"""
    assert due(20, runs=(15, 0)) == 15

def test_nothing_due_before_the_open():
    """Screen nothing on a tick before the open"""
    assert due(-1) is None

def test_a_run_dropped_from_the_settings_still_counts_as_done():
    """Wait for runs after one done today that the settings no longer list (changed between restarts)"""
    assert (due(20, done={10}), due(20, done={20}, runs=(0, 15, 30))) == (15, None)

def test_a_run_isnt_due_a_second_early():
    """Wait for the run's whole minute: 14 minutes 59 seconds isn't 15"""
    assert due(14 + 59 / 60, done={0}) is None
