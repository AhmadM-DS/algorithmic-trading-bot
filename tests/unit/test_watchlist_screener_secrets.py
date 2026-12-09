"""
test_watchlist_screener_secrets.py
Unit tests for the screener's FMP key: read through credentials, and a missing one stops the screen so the watchlist
retries
"""

#Third Party Libraries
import pytest

#Local Imports
from watchlist import screener
from config.constants import DEFAULT_FILTERS
from credentials import MissingSecret

class EmptyGainers:
    """Stands in for FMP's answer: no gainers today"""

    def raise_for_status(self):
        pass

    def json(self):
        return []

class FakeGet:
    """Stands in for requests.get: keeps each call's headers and answers with no gainers"""

    def __init__(self):
        self.headers = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.headers.append(headers)
        return EmptyGainers()

def test_screener_sends_the_key_from_the_secret_store(monkeypatch, use_secrets):
    """Send FMP_API_KEY from the secret store in the request header"""
    use_secrets({"FMP_API_KEY": "fake-fmp-key"})
    get = FakeGet()
    monkeypatch.setattr(screener.requests, "get", get)

    screened = screener.screen(DEFAULT_FILTERS, 30)

    assert (screened.hits, get.headers) == ((), [{"apikey": "fake-fmp-key"}])

def test_missing_key_stops_the_screen_before_any_request(monkeypatch, use_secrets):
    """Raise MissingSecret without calling FMP, so the watchlist job fails and retries next tick"""
    use_secrets({})
    get = FakeGet()
    monkeypatch.setattr(screener.requests, "get", get)

    with pytest.raises(MissingSecret, match="FMP_API_KEY isn't in"):
        screener.screen(DEFAULT_FILTERS, 30)
    assert get.headers == []

def test_key_in_an_environment_variable_is_not_used(monkeypatch, use_secrets):
    """Ignore an FMP_API_KEY environment variable: the key comes only from the secret store"""
    monkeypatch.setenv("FMP_API_KEY", "fake-fmp-key")
    use_secrets({})
    monkeypatch.setattr(screener.requests, "get", FakeGet())

    with pytest.raises(MissingSecret, match="FMP_API_KEY isn't in"):
        screener.screen(DEFAULT_FILTERS, 30)
