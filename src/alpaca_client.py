"""
alpaca_client.py
Responsible for connecting to the Alpaca API.
"""

#Third Party Library
from alpaca.trading.client import TradingClient
from alpaca.data.historical.stock import StockHistoricalDataClient

#Local Imports
from config.constants import MAX_CALLS
from execution.rate_limiter import ApiUsage, RateLimiter, RateLimitedSession


def api_usage(client) -> ApiUsage:
    """Return a client's Alpaca call counts for monitoring

    Parameters:
        client: A client built by create_alpaca_trading_client or create_alpaca_shd_client

    Returns:
        An ApiUsage (calls in the last window, total calls, Alpaca's last remaining count)

    Raises:
        TypeError if the client has no rate limiter, since its calls aren't counted
    """
    session = getattr(client, "_session", None)
    if not isinstance(session, RateLimitedSession):
        raise TypeError(f"{type(client).__name__} has no rate limiter (session {type(session).__name__}). "
                        f"Expected a client built through alpaca_client")
    return session.usage()

def _attach_limiter(client, max_calls: int = MAX_CALLS):
    if hasattr(client, "_session"):
        client._session = RateLimitedSession(RateLimiter(max_calls=max_calls))
    else:
        raise AttributeError(
            f"{type(client).__name__} has no '_session'. alpaca-py may have changed; rate limiter not attached."
        )

def create_alpaca_trading_client(api_key, secret_key, paper=True):
    """Creates an Alpaca trading client
    Parameters:
        api_key: Your Alpaca API Key
        secret_key: Your Alpaca Secret Key
        paper (bool): Alpaca trading mode where PAPER:True, LIVE:False
    """
    trading_client = TradingClient(api_key=api_key, secret_key=secret_key, paper=paper)
    _attach_limiter(trading_client)
    return trading_client

def create_alpaca_shd_client(api_key, secret_key, max_calls: int = MAX_CALLS):
    """Creates an Alpaca StockHistoricalDataClient for data handling
    Parameters:
        api_key: Your Alpaca API Key
        secret_key: Your Alpaca Secret Key
        max_calls (int): Calls a minute its rate limiter allows: the market data plan's data_max_calls
    """
    stock_historical_client = StockHistoricalDataClient(api_key=api_key, secret_key=secret_key)
    _attach_limiter(stock_historical_client, max_calls)
    return stock_historical_client