"""
keys.py
Name what the cycle's watches track, so a failure is closed by reading its fields, never by its shape
"""

#Standard Library
from dataclasses import dataclass

@dataclass(frozen=True)
class SignalKey:
    """One strategy's signal in one ticker failing, in the step watch: its review ("review") or its sell without a
    snapshot ("sell")"""
    kind: str
    strategy: str
    ticker: str

@dataclass(frozen=True)
class TimeFrameKey:
    """One time frame's work failing, in the fetch watch: its candle fetch ("fetch"), its run ("run"), its
    data_health save ("data_health") or one ticker's data check ("data_check", with the ticker)"""
    kind: str
    time_frame: str
    ticker: str | None = None
