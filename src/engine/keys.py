"""
keys.py
Name what the cycle's watches track, so a failure is closed by reading its fields, never by its shape
"""

#Standard Library
from dataclasses import dataclass

@dataclass(frozen=True)
class SignalKey:
    """One strategy's signal in one ticker failing, in the step watch: its review or its sell without a snapshot"""
    kind: str
    strategy: str
    ticker: str

@dataclass(frozen=True)
class TimeFrameKey:
    """One time frame's work failing, in the fetch watch or the data check watch

    In the fetch watch: its candle fetch ("fetch"), its run ("run"), its data_health save ("data_health") or the
    market's candles missing from its fetch ("market"); in the data check watch, one ticker's data check ("data_check").
    """
    kind: str
    time_frame: str
    ticker: str | None = None

@dataclass(frozen=True)
class StrategyKey:
    """One strategy failing on one ticker, in the error watch"""
    strategy: str
    ticker: str

@dataclass(frozen=True)
class FeatureKey:
    """One feature failing on one strategy's signals in one ticker, in the feature watch"""
    name: str
    strategy: str
    ticker: str

@dataclass(frozen=True)
class SnapshotKey:
    """One running strategy missing from the cycle's risk snapshot, in the snapshot watch"""
    strategy: str
