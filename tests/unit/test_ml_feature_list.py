"""
test_ml_feature_list.py
Guard tests for the feature list: names fit their column, and nothing changes without a FEATURE_VERSION bump
"""

#Standard Library
import re
import runpy

#Third Party Libraries
import pytest

#Local Imports
import config.constants
from indicators.indicators import candles_needed
from ml import FEATURE_NAMES, FEATURE_VERSION, features
from ml.features import FEATURES

PINNED = {
    "1.0.0": {"entry_price": 0, "stop_distance": 0, "target_distance": 0, "reward_to_risk": 0, "return_1": 2,
              "return_5": 6, "return_20": 21, "volatility_20": 21, "relative_volume_20": 21, "gap": 27,
              "time_of_day": 0, "minutes_since_open": 0, "weekday": 0},
}
"""{FEATURE_VERSION: {feature: candles it reads}}; a name carries its window, so a change adds a new version here"""

def test_feature_list_matches_its_version():
    """Fail when a feature, window or candle count changes without a FEATURE_VERSION bump and a new PINNED entry"""
    assert {name: feature.candles for name, feature in FEATURES["stock"].items()} == PINNED[FEATURE_VERSION]

def test_feature_names_list_every_feature_once():
    """Give the training view every feature's name, sorted"""
    assert FEATURE_NAMES == tuple(sorted(PINNED[FEATURE_VERSION]))

@pytest.mark.parametrize("name", FEATURE_NAMES)
def test_feature_name_fits_its_column(name):
    """Keep every name within signal_features.name (50 characters)"""
    assert len(name) <= 50

@pytest.mark.parametrize("name", FEATURE_NAMES)
def test_feature_name_has_one_spelling(name):
    """Use only lowercase letters, digits and _, so no name matches the builder's own problem names"""
    assert re.fullmatch("[a-z0-9_]+", name)

@pytest.mark.parametrize("name", FEATURE_NAMES)
def test_feature_name_never_looks_like_a_strategy_feature(name):
    """Keep shared names out of the strategy. prefix, so the two can never clash"""
    assert not name.startswith("strategy.")

def test_feature_version_has_three_parts():
    """Write the version as x.x.x, like every other version"""
    assert len(FEATURE_VERSION.split(".")) == 3

def test_bad_seed_tolerance_never_stops_the_feature_list_from_loading(monkeypatch):
    """Load with a SEED_TOLERANCE check_settings would refuse, since a bad setting must never crash the startup"""
    monkeypatch.setattr(config.constants, "SEED_TOLERANCE", 1)

    loaded = runpy.run_path(features.__file__)

    assert loaded["feature_candles"]("stock") == 27

def test_indicator_features_declare_the_candles_their_indicator_needs():
    """Match the indicators' own count; relative volume reads one more, for the candle it compares"""
    stock = FEATURES["stock"]

    assert stock["volatility_20"].candles == candles_needed(("volatility", 20), 0.01)
    assert stock["relative_volume_20"].candles == candles_needed(("average_volume", 20), 0.01) + 1
