"""
alpaca_client.py
Build every Alpaca client with its rate limiter attached
"""

#Third Party Libraries
from alpaca.trading.client import TradingClient
from alpaca.data.historical.stock import StockHistoricalDataClient

#Local Imports
from config.constants import MAX_CALLS
from execution.rate_limiter import ApiUsage, RateLimiter, RateLimitedSession


def api_usage(client) -> ApiUsage:
    """Return a client's Alpaca call counts for monitoring

    Parameters:
        client (TradingClient | StockHistoricalDataClient): A client built by this file

    Returns:
        An ApiUsage (calls in the last window, total calls, Alpaca's last remaining count)

    Raises:
        TypeError if the client has no rate limiter
    """
    session = getattr(client, "_session", None)
    if not isinstance(session, RateLimitedSession):
        raise TypeError(f"{type(client).__name__} has no rate limiter (session {type(session).__name__}). "
                        f"Expected a client built through alpaca_client")
    return session.usage()

def _attach_limiter(client, max_calls: int = MAX_CALLS):
    """Give a client a rate-limited session; raise AttributeError if alpaca-py's client has no session"""
    if hasattr(client, "_session"):
        client._session = RateLimitedSession(RateLimiter(max_calls=max_calls))
    else:
        raise AttributeError(
            f"{type(client).__name__} has no '_session'. alpaca-py may have changed; rate limiter not attached."
        )

def create_alpaca_trading_client(api_key, secret_key, paper=True):
    """Build an Alpaca trading client with its rate limiter

    Parameters:
        api_key (str): The Alpaca API key
        secret_key (str): The Alpaca secret key
        paper (bool): True for paper trading, False for live

    Returns:
        The TradingClient

    Raises:
        AttributeError if alpaca-py's client has no session to limit
    """
    trading_client = TradingClient(api_key=api_key, secret_key=secret_key, paper=paper)
    _attach_limiter(trading_client)
    return trading_client

def create_alpaca_shd_client(api_key, secret_key, max_calls: int = MAX_CALLS):
    """Build an Alpaca market data client with its rate limiter

    Parameters:
        api_key (str): The Alpaca API key
        secret_key (str): The Alpaca secret key
        max_calls (int): Calls a minute its rate limiter allows: the market data plan's data_max_calls

    Returns:
        The StockHistoricalDataClient

    Raises:
        AttributeError if alpaca-py's client has no session to limit
    """
    stock_historical_client = StockHistoricalDataClient(api_key=api_key, secret_key=secret_key)
    _attach_limiter(stock_historical_client, max_calls)
    return stock_historical_client