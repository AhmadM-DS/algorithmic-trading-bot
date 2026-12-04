"""
inputs.py
Hold FeatureInputs: everything known when a signal fires that a feature may be calculated from
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

#Third Party Libraries
import pandas as pd

#Local Imports
from data import NEW_YORK
from strategies import Signal

@dataclass(frozen=True)
class FeatureInputs:
    """The decision-time inputs of one signal; live trading and backtests build the same thing"""
    signal: Signal
    candles: pd.DataFrame
    now: datetime
    calendar: dict
    asset_class: str

    @property
    def local_now(self) -> datetime:
        """Return now in New York time"""
        return self.now.astimezone(ZoneInfo(NEW_YORK))
