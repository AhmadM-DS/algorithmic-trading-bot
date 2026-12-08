"""
watch.py
Remember between cycles which positions are being closed and which alerts already went out
"""

#Standard Library
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

@dataclass(frozen=True)
class Closing:
    """One position the bot is closing: why, since when (naive UTC, the stuck-close clock), the signal that asked for
    it (None for exits), when that signal handed it over (naive UTC) and whether the close started cancelling its
    orders (touched: its stop and target may be gone)"""
    exit_reason: str
    since: datetime
    signal_id: int | None = None
    handed_at: datetime | None = None
    touched: bool = False

class ExitWatch:
    """What the exits remember between cycles; the engine keeps one for as long as it runs

    Lost on a restart. A close that already sent a sell is found again from the database (end-of-day positions,
    earlier-day leftovers and sells already tried), so only its stuck-close clock restarts; a signal sell handed
    to the sweep before any sell was sent lives only here, so a restart loses it (the strategy signals again, or
    a day position closes at the end of the day).
    """

    def __init__(self):
        self.closing = {}
        self.failing_closes = set()
        self._sent = set()

    def start(self, position_id: int, exit_reason: str, now: datetime, signal_id: int | None = None):
        """Start the clock on a close; one already running keeps its first reason and time, and takes a newer signal
        with its handoff time (6.5c D5)

        Parameters:
            position_id (int): The position being closed
            exit_reason (str): Why, e.g. "end_of_day" or "signal"
            now (datetime): The time now, naive UTC
            signal_id (int | None): The signal that asked for the sell; None for exits and the sweep's retries
        """
        closing = self.closing.get(position_id)
        if closing is None:
            self.closing[position_id] = Closing(exit_reason, now, signal_id, handed_at=now)
        elif signal_id is not None:
            self.closing[position_id] = replace(closing, signal_id=signal_id, handed_at=now)

    def touch(self, position_id: int):
        """Record that a running close started cancelling its orders, so it's never dropped as untouched

        Parameters:
            position_id (int): The position being closed
        """
        closing = self.closing.get(position_id)
        if closing is not None:
            self.closing[position_id] = replace(closing, touched=True)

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
        """Stop tracking a position that's closed; a failing close of it is closed without an alert

        Parameters:
            position_id (int): The position
        """
        self.closing.pop(position_id, None)
        self.failing_closes.discard(position_id)

    def close_failed(self, position_id: int) -> bool:
        """Record that a position's close failed (a bug or a database error); return True when it starts failing

        Parameters:
            position_id (int): The position

        Returns:
            True only on the first failure since it last worked
        """
        if position_id in self.failing_closes:
            return False
        self.failing_closes.add(position_id)
        return True

    def close_worked(self, position_id: int) -> bool:
        """Record that a position's close ran without failing; return True when that ends a failure

        Parameters:
            position_id (int): The position

        Returns:
            True only when the position's close was failing
        """
        if position_id not in self.failing_closes:
            return False
        self.failing_closes.discard(position_id)
        return True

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
