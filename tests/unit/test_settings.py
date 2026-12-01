"""
test_settings.py
Unit tests for the shared settings: the market data profiles and which settings-file values are masked
"""

#Third Party Libraries
import pytest

#Local Imports
from config.constants import MARKET_DATA_PROFILES
from config.settings import MASK_ENV_VARS, SettingsError, get_market_data_profile
from credentials import SECRET_NAMES

def test_every_market_data_plan_loads():
    """Return each plan's own profile"""
    for plan, profile in MARKET_DATA_PROFILES.items():
        assert get_market_data_profile(plan, MARKET_DATA_PROFILES) is profile

def test_profiles_have_required_keys():
    """Give every profile the values the data module reads"""
    needed = {"feed", "lag_minutes", "min_time_frame_minutes", "price_feed", "max_price_age_seconds"}

    assert all(needed <= profile.keys() for profile in MARKET_DATA_PROFILES.values())

def test_profiles_check_prices_against_a_saveable_feed():
    """Check prices against a feed order_reviews accepts, with a positive age limit"""
    for profile in MARKET_DATA_PROFILES.values():
        assert profile["price_feed"] in ("sip", "iex") and profile["max_price_age_seconds"] > 0

def test_unknown_market_data_plan():
    """Raise for a misspelled plan"""
    with pytest.raises(SettingsError, match="Received 'delyaed' instead of one of"):
        get_market_data_profile("delyaed", MARKET_DATA_PROFILES)

def test_only_the_database_user_is_masked_from_the_settings_file():
    """Mask DB_USER from the settings file; every secret is masked by credentials when it's read"""
    assert MASK_ENV_VARS == ["DB_USER"]
    assert set(MASK_ENV_VARS).isdisjoint(SECRET_NAMES)
