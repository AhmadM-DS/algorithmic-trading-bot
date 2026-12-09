"""
timing.py
When the screener runs: at set minutes after the open, missed runs collapsed into one, never before a failed run's
retry time or from the last buy time (6.6 D1, D3)
"""

#Standard Library
from datetime import datetime

def due_run(run_minutes, done, opened_at: datetime, now: datetime, *, stop_at: datetime,
            retry_at: datetime | None) -> int | None:
    """Return the screener run due now, or None

    The latest run whose minute has passed and that comes after every run already done, so a start after the open
    does one screen for all the runs it missed, and an earlier run is never done after a later one.

    Parameters:
        run_minutes (iterable): SCREEN_RUN_MINUTES, minutes after the open
        done (iterable): Run minutes already done today
        opened_at (datetime): Today's open, timezone-aware
        now (datetime): The tick's time, timezone-aware
        stop_at (datetime): The last buy time; nothing is due from then on
        retry_at (datetime | None): When a failed run may screen again; None when the last run didn't fail

    Returns:
        The run's minute, or None when no run is due
    """
    if now >= stop_at or (retry_at is not None and now < retry_at):
        return None
    minutes = (now - opened_at).total_seconds() / 60
    latest_done = max(done, default=-1)
    passed = [run for run in run_minutes if latest_done < run <= minutes]
    return max(passed, default=None)
