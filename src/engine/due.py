"""
due.py
Decide whether a strategy runs this tick: only when its time frame has closed a candle it hasn't run on
"""

#Standard Library
from datetime import datetime

def is_due(newest_close: datetime | None, last_close: datetime | None) -> bool:
    """Return True if a strategy should run on its newest closed candle this tick

    With no memory of the last candle it ran on (after a restart), the current candle is never due: a tick
    before the restart may already have handled it (and bought), so the strategy waits for the next candle. The
    cycle remembers the current candle then, so the next one is due.

    Parameters:
        newest_close (datetime | None): When its time frame's newest finished candle ended (latest_close)
        last_close (datetime | None): When the candle it last ran on ended; None after a restart

    Returns:
        True if the strategy is due
    """
    if newest_close is None or last_close is None:
        return False
    return newest_close > last_close
