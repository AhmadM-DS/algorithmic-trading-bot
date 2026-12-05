"""
engine_samples.py
Shared candle fakes, a broker that can trade, and test-only strategies for the engine's integration tests
"""

#Standard Library
from decimal import Decimal
from types import SimpleNamespace

#Third Party Libraries
import pandas as pd

#Local Imports
from execution.broker import BrokerAccount, BrokerOrder, BrokerUnavailable, OrderRejected
from exit_samples import FakeExitBroker
from strategies.base import Strategy

LIVE_PROFILE = {"feed": "sip", "lag_minutes": 0, "min_time_frame_minutes": 1, "price_feed": "sip",
                "max_price_age_seconds": 60}

def ny(text):
    return pd.Timestamp(text, tz="America/New_York").tz_convert("UTC")

CALENDAR = {day.date(): {"open": ny(f"{day.date()} 09:30"), "close": ny(f"{day.date()} 16:00")}
            for day in pd.bdate_range("2026-11-02", "2026-11-25")}

def alpaca_bars(symbol, ny_times=("09:30", "09:45", "10:00", "10:15"), day="2026-11-25"):
    """Alpaca-shaped 15Min bars for one ticker on one day, closes 1.0, 2.0, 3.0 ..."""
    stamps = pd.to_datetime([f"{day} {t}" for t in ny_times]).tz_localize("America/New_York").tz_convert("UTC")
    frame = pd.DataFrame({"symbol": symbol, "timestamp": stamps, "open": 1.0, "high": 1.0, "low": 1.0,
                          "close": [float(i + 1) for i in range(len(stamps))], "volume": 100.0,
                          "trade_count": 1.0, "vwap": 1.0})
    return frame.set_index(["symbol", "timestamp"])

class FakeDataClient:
    """Returns the bars it was built with for every request (SPY's too, like the market, unless market=False), or
    raises error for the time frames in fail; answers latest-trade requests with prices traded at traded_at, or
    raises price_error; records each bars request"""

    def __init__(self, *tickers, error=None, fail=(), prices=None, traded_at=None, price_error=None, market=True):
        symbols = [*tickers, *(["SPY"] if market and tickers and "SPY" not in tickers else [])]
        self.bars = pd.concat([alpaca_bars(ticker) for ticker in symbols]) if symbols else pd.DataFrame()
        self.error, self.fail = error, set(fail)
        self.prices, self.traded_at, self.price_error = prices or {}, traded_at, price_error
        self.requests = []

    def get_stock_bars(self, request):
        self.requests.append(request)
        if request.timeframe.value in self.fail:
            raise self.error
        return SimpleNamespace(df=self.bars)

    def get_stock_latest_trade(self, request):
        if self.price_error is not None:
            raise self.price_error
        symbols = request.symbol_or_symbols
        return {ticker: SimpleNamespace(price=price, timestamp=self.traded_at)
                for ticker, price in self.prices.items() if ticker in symbols}

class Buyer(Strategy):
    """Test-only strategy: buys every ticker at its last close"""
    NAME = "buyer"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    LOOKBACK_WINDOW = 3
    VERSION = "1.0.0"

    def generate_signal(self, ticker, candles, position):
        return self.make_signal(ticker=ticker, side="buy", reason="test", entry_price=candles["close"].iloc[-1],
                                features={})

class ShortBuyer(Buyer):
    """Test-only strategy: Buyer that reads only the newest candle"""
    NAME = "short_buyer"
    LOOKBACK_WINDOW = 1

class Recorder(Strategy):
    """Test-only strategy: records the candles and position it was given, signals nothing"""
    NAME = "recorder"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    LOOKBACK_WINDOW = 2
    VERSION = "1.0.0"

    def __init__(self):
        self.seen = {}

    def generate_signal(self, ticker, candles, position):
        self.seen[ticker] = (list(candles["close"]), position)
        return None

class Scribbler(Strategy):
    """Test-only strategy: overwrites the candles it was given in place, signals nothing"""
    NAME = "scribbler"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    LOOKBACK_WINDOW = 3
    VERSION = "1.0.0"

    def generate_signal(self, ticker, candles, position):
        candles.loc[:, "close"] = 999.0
        return None

class Faulty(Buyer):
    """Test-only strategy: raises on MSFT, buys everything else"""
    NAME = "faulty"

    def generate_signal(self, ticker, candles, position):
        if ticker == "MSFT":
            raise ValueError("bad MSFT")
        return super().generate_signal(ticker, candles, position)

class Seller(Buyer):
    """Test-only strategy: sells every ticker"""
    NAME = "seller"

    def generate_signal(self, ticker, candles, position):
        return self.make_signal(ticker=ticker, side="sell", reason="test", entry_price=candles["close"].iloc[-1],
                                features={})

class Wordy(Buyer):
    """Test-only strategy: returns text instead of a Signal on MSFT, buys everything else"""
    NAME = "wordy"

    def generate_signal(self, ticker, candles, position):
        return "buy" if ticker == "MSFT" else super().generate_signal(ticker, candles, position)

class HalfHourBuyer(Buyer):
    """Test-only strategy: Buyer on 30Min candles"""
    NAME = "half_hour"
    TIME_FRAME = "30Min"
    LOOKBACK_WINDOW = 1

class TradingBroker(FakeExitBroker):
    """FakeExitBroker that also reads a $1,000 account and takes bracket buys (or rejects them, or can't be asked
    for the account, or for the share counts; or refuses sells)"""

    def __init__(self, orders=(), positions=None, account_error=False, reject_buys=False, positions_error=None,
                 sell_error=None):
        super().__init__(orders, positions, positions_error=positions_error, sell_error=sell_error)
        self.account_error, self.reject_buys = account_error, reject_buys

    def get_account(self):
        if self.account_error:
            raise BrokerUnavailable("No answer from Alpaca: read timed out")
        return BrokerAccount(Decimal("1000"), Decimal("1000"), Decimal("4000"))

    def submit_bracket_buy(self, client_order_id, ticker, quantity, time_in_force, stop_price, target_price):
        self.calls.append(("buy", ticker, quantity, time_in_force, stop_price, target_price))
        if self.reject_buys:
            raise OrderRejected("insufficient buying power")
        return BrokerOrder(f"alpaca-{client_order_id}", client_order_id, "buy", "market", time_in_force, "accepted",
                           quantity, 0, None, None, None)

    def buys(self) -> list:
        """Return (ticker, quantity, time in force, stop, target) of every bracket buy sent"""
        return [call[1:] for call in self.calls if call[0] == "buy"]
