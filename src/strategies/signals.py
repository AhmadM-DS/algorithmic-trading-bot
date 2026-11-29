"""
signals.py
Hold the Signal a strategy returns when it wants to buy or sell
"""

#Standard Library
from dataclasses import dataclass
import math

#Local Imports
from logger import signals_log

TICKER_LENGTH = 10
REASON_LENGTH = 256
VERSION_LENGTH = 20

def _valid_price(price) -> bool:
    """Return True for a finite number above 0"""
    return price is not None and math.isfinite(price) and price > 0

@dataclass(frozen=True)
class Signal:
    """What a strategy decided and why; the engine adds quantity, timing and the skip result"""
    side: str
    time_frame: str
    holding_type: str
    entry_price: float | None
    stop_price: float | None
    target_price: float | None
    reason: str
    strategy_version: str
    ticker: str
    features: dict

    def __post_init__(self):
        """Reject a signal the signals table can't hold, which means a bug in the strategy

        A sell is never lost to a bad candle or a long text: one with a missing or bad entry price is kept with
        entry_price None, and a reason longer than its column is cut to fit (both logged).
        """
        if self.side not in ("buy", "sell"):
            raise ValueError(f"Unknown side {self.side!r}. Expected 'buy' or 'sell'")
        if self.side == "sell" and not _valid_price(self.entry_price):
            if self.entry_price is not None:
                signals_log.warning(f"Sell of {self.ticker} kept without its entry price {self.entry_price!r}")
            object.__setattr__(self, "entry_price", None)
        if self.side == "sell" and len(self.reason) > REASON_LENGTH:
            signals_log.warning(f"Sell of {self.ticker}: reason cut from {len(self.reason)} to {REASON_LENGTH} "
                                "characters")
            object.__setattr__(self, "reason", self.reason[:REASON_LENGTH])
        prices = {"entry_price": self.entry_price, "stop_price": self.stop_price, "target_price": self.target_price}
        for field, price in prices.items():
            if price is None and (field != "entry_price" or self.side == "sell"):
                continue
            if not _valid_price(price):
                raise ValueError(f"{field} {price!r} isn't valid for {self.ticker}. Expected a number above 0")
        limits = {"ticker": (self.ticker, TICKER_LENGTH), "reason": (self.reason, REASON_LENGTH),
                  "strategy_version": (self.strategy_version, VERSION_LENGTH)}
        for field, (text, limit) in limits.items():
            if len(text) > limit:
                raise ValueError(f"{field} is {len(text)} characters. Expected at most {limit}, the size of its "
                                 "column")
