"""
inputs.py
Hold MarketInputs: everything known about a ticker, the market and the bot when a decision is made, which a
feature may be calculated from
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

#Third Party Libraries
import pandas as pd

#Local Imports
from data import NEW_YORK

WATCHLIST_SOURCES = ("screened", "popular", "held")
"""How a ticker got on a strategy's list: a screener hit, the popular fill, or only a position it holds"""

@dataclass(frozen=True)
class BotInputs:
    """The bot's state when a decision is made, from the cycle's risk snapshot: every open position and unfilled
    buy, and the deciding strategy's mode, open positions, realized P/L today ({holding type: P/L}, a type with
    nothing closed left out) and the budget it trades with"""
    open_positions: int
    strategy_mode: str
    strategy_open_positions: int
    strategy_daily_pnl: dict
    strategy_budget: float

@dataclass(frozen=True)
class MarketInputs:
    """The decision-time inputs that aren't the signal, so the exit slot can reuse every feature that reads only
    these; live trading and backtests build the same thing

    holding_type is the signal's (or, for the exit slot, the position's); market_candles are MARKET_TICKER's candles
    on the same time frame (None when the fetch brought none); bot is None without a risk snapshot; watchlist_source
    is "screened", "popular" or "held" (on the list only for a position). Every field is required, so a caller can't
    leave one out and save fewer features unnoticed.
    """
    ticker: str
    time_frame: str
    holding_type: str
    candles: pd.DataFrame
    market_candles: pd.DataFrame | None
    bot: BotInputs | None
    watchlist_source: str
    now: datetime
    calendar: dict
    asset_class: str

    def __post_init__(self):
        """Reject an unknown watchlist_source, since it would read as held"""
        if self.watchlist_source not in WATCHLIST_SOURCES:
            raise ValueError(f"Invalid watchlist_source {self.watchlist_source!r}. Expected one of "
                             f"{list(WATCHLIST_SOURCES)}")

    @property
    def local_now(self) -> datetime:
        """Return now in New York time"""
        return self.now.astimezone(ZoneInfo(NEW_YORK))
