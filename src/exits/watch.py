"""
watch.py
Remember between cycles which positions are being closed and which alerts already went out
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime, timedelta

@dataclass(frozen=True)
class Closing:
    """One position the bot is closing: why, since when (naive UTC), and the signal that asked for it (None for
    exits)"""
    exit_reason: str
    since: datetime
    signal_id: int | None = None

class ExitWatch:
    """What the exits remember between cycles; the engine keeps one for as long as it runs

    Lost on a restart. A close that already sent a sell is found again from the database (end-of-day positions,
    earlier-day leftovers and sells already tried), so only its stuck-close clock restarts; a signal sell handed
    to the sweep before any sell was sent lives only here, so a restart loses it (the strategy signals again, or
    a day position closes at the end of the day).
    """

    def __init__(self):
        self.closing = {}
        self._sent = set()

    def start(self, position_id: int, exit_reason: str, now: datetime, signal_id: int | None = None):
        """Start the clock on a close, keeping the first reason, time and signal if it's already running

        Parameters:
            position_id (int): The position being closed
            exit_reason (str): Why, e.g. "end_of_day" or "signal"
            now (datetime): The time now, naive UTC
            signal_id (int | None): The signal that asked for the sell; None for exits
        """
        self.closing.setdefault(position_id, Closing(exit_reason, now, signal_id))

    def signal_id(self, position_id: int) -> int | None:
        """Return the signal a running close was asked for by, or None (an exit, or not being closed)

        Parameters:
            position_id (int): The position

        Returns:
            The signal_id, or None
        """
        closing = self.closing.get(position_id)
        return closing.signal_id if closing else None

    def reason(self, position_id: int) -> str | None:
        """Return the exit reason a running close started with, or None if the position isn't being closed

        Parameters:
            position_id (int): The position

        Returns:
            The exit reason, or None
        """
        closing = self.closing.get(position_id)
        return closing.exit_reason if closing else None

    def forget(self, position_id: int):
        """Stop tracking a position that's closed

        Parameters:
            position_id (int): The position
        """
        self.closing.pop(position_id, None)

    def first_time(self, key: tuple) -> bool:
        """Return True the first time a key is seen, so each alert goes out once

        Parameters:
            key (tuple): What the alert is about, e.g. ("leftover", 42)

        Returns:
            True if the key is new
        """
        if key in self._sent:
            return False
        self._sent.add(key)
        return True

    def stuck(self, position_id: int, now: datetime, minutes: int) -> bool:
        """Return True once when a close has been running for at least minutes

        Parameters:
            position_id (int): The position
            now (datetime): The time now, naive UTC
            minutes (int): How long a close may run before it counts as stuck

        Returns:
            True only on the first check past the limit
        """
        closing = self.closing.get(position_id)
        if closing is None or now - closing.since < timedelta(minutes=minutes):
            return False
        return self.first_time(("stuck", position_id, closing.since))
