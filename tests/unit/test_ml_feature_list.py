"""
test_ml_feature_list.py
Guard tests for the feature list: names fit their column, and nothing changes without a FEATURE_VERSION bump
"""

#Standard Library
from datetime import date, datetime, timezone
import re
import runpy

#Third Party Libraries
import pandas as pd
import pytest

#Local Imports
import config.constants
from indicators.indicators import candles_needed
from ml import FEATURE_NAMES, FEATURE_VERSION, BotInputs, MarketInputs, build_features, features
from ml.features import FEATURES
from strategies import Signal

PINNED = {
    "1.0.0": {"entry_price": 0, "stop_distance": 0, "target_distance": 0, "reward_to_risk": 0, "return_1": 2,
              "return_5": 6, "return_20": 21, "volatility_20": 21, "relative_volume_20": 21, "gap": 27,
              "time_of_day": 0, "minutes_since_open": 0, "weekday": 0},
    "1.1.0": {"entry_price": 0, "stop_distance": 0, "target_distance": 0, "reward_to_risk": 0, "return_1": 2,
              "return_5": 6, "return_20": 21, "volatility_20": 21, "relative_volume_20": 21, "gap": 27,
              "time_of_day": 0, "minutes_since_open": 0, "weekday": 0, "lag_seconds": 1, "missing_candles_20": 21,
              "spy_return_1": 2, "spy_return_5": 6, "spy_return_20": 21, "spy_day_return": 26, "open_positions": 0,
              "strategy_open_positions": 0, "strategy_pnl_today": 0, "screened": 0, "popular": 0},
}
"""{FEATURE_VERSION: {feature: candles it reads}}; a name carries its window, so a change adds a new version here"""

GOLDEN = {
    "1.0.0": {"entry_price": 21.0, "gap": 0.034482758620689724, "minutes_since_open": 75.0,
              "relative_volume_20": 1.069182389937107, "return_1": -0.019138755980861122,
              "return_20": -0.014423076923076983, "return_5": 0.009852216748768461, "reward_to_risk": 2.0,
              "stop_distance": 0.023809523809523808, "target_distance": 0.047619047619047616, "time_of_day": 10.75,
              "volatility_20": 0.026249506810456427, "weekday": 1.0},
    "1.1.0": {"entry_price": 21.0, "gap": 0.034482758620689724, "lag_seconds": 0.0, "minutes_since_open": 75.0,
              "missing_candles_20": 0.0, "open_positions": 4.0, "popular": 0.0, "relative_volume_20": 1.069182389937107,
              "return_1": -0.019138755980861122, "return_20": -0.014423076923076983, "return_5": 0.009852216748768461,
              "reward_to_risk": 2.0, "screened": 1.0, "spy_day_return": -0.04166666666666663,
              "spy_return_1": 0.006250000000000089, "spy_return_20": 0.00249066002490661,
              "spy_return_5": 0.004993757802746579, "stop_distance": 0.023809523809523808,
              "strategy_open_positions": 2.0, "strategy_pnl_today": 0.0175, "target_distance": 0.047619047619047616,
              "time_of_day": 10.75, "volatility_20": 0.026249506810456427, "weekday": 1.0},
}
"""{FEATURE_VERSION: what each feature saves from golden_inputs()}; a formula change shows up here even when the
name and candle count stay the same. Pinned from the code, so it catches a change, not a wrong formula (the value
tests do that). Never change golden_inputs()' existing values, or versions can't be compared; a new input field may
be added"""

PATCHED = {}
"""{patch version: the features whose values it fixed}, the only values a patch may change (docs/ml.md, versions)"""

def golden_inputs() -> tuple[Signal, MarketInputs]:
    """One fixed buy at 10:45 New York on Tuesday Dec 1, 2026, with 30 uneven 15Min candles from Monday on, SPY's
    beside them, a live strategy and a screener hit"""
    starts = [*pd.date_range("2026-11-30 14:45", "2026-11-30 20:45", freq="15min", tz="UTC"),
              *pd.date_range("2026-12-01 14:30", "2026-12-01 15:30", freq="15min", tz="UTC")]
    closes = [20 + (i * 7 % 11) / 10 for i in range(len(starts))]
    candles = pd.DataFrame({"timestamp": starts, "open": [c - 0.05 * (i % 3 - 1) for i, c in enumerate(closes)],
                            "high": [c + 0.2 for c in closes], "low": [c - 0.2 for c in closes], "close": closes,
                            "volume": [1000 + (i * 37 % 13) * 100 for i in range(len(starts))]})
    signal = Signal(side="buy", time_frame="15Min", holding_type="day", entry_price=21.0, stop_price=20.5,
                    target_price=22.0, reason="golden", strategy_version="1.0.0", ticker="AAPL", features={})
    calendar = {day: {"open": pd.Timestamp(f"{day} 14:30", tz="UTC"), "close": pd.Timestamp(f"{day} 21:00", tz="UTC")}
                for day in (date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1))}
    spy = candles.assign(open=candles["open"] * 20, close=[400 + (i * 5 % 7) / 2 for i in range(len(starts))])
    bot = BotInputs(open_positions=4, strategy_mode="live", strategy_open_positions=2,
                    strategy_daily_pnl={"day": 35.0}, strategy_budget=2000.0)
    return signal, MarketInputs(ticker="AAPL", time_frame="15Min", holding_type="day", candles=candles,
                                market_candles=spy, bot=bot,
                                watchlist_source="screened", now=datetime(2026, 12, 1, 15, 45, tzinfo=timezone.utc),
                                calendar=calendar, asset_class="stock")

def version(text: str) -> tuple:
    """Return "1.2.3" as (1, 2, 3), so versions sort by number"""
    return tuple(int(part) for part in text.split("."))

def changed_values(earlier: str, later: str) -> set:
    """Return the features of the earlier version that the later one gives other values, or leaves out"""
    old, new = GOLDEN[earlier], GOLDEN[later]
    return {name for name, value in old.items() if name not in new or new[name] != pytest.approx(value)}

def test_feature_values_match_their_version():
    """Fail when a feature's formula changes without a FEATURE_VERSION bump and a new GOLDEN entry"""
    built = build_features(*golden_inputs())

    assert built.problems == {}
    assert built.values == pytest.approx(GOLDEN[FEATURE_VERSION])

def test_every_version_is_pinned_with_its_candles_and_values():
    """Keep PINNED and GOLDEN in step, with the current version the newest"""
    assert set(GOLDEN) == set(PINNED)
    assert max(PINNED, key=version) == FEATURE_VERSION

def test_a_minor_or_patch_bump_keeps_every_earlier_feature():
    """Change or drop a feature's meaning only in a new major: within one, each later version keeps every earlier
    feature with its candles and values, except the values a patch says it fixed"""
    ordered = sorted(PINNED, key=version)
    for earlier, later in zip(ordered, ordered[1:]):
        if version(earlier)[0] != version(later)[0]:
            continue
        assert PINNED[earlier].items() <= PINNED[later].items(), f"{later} changed or dropped a feature's candles"
        assert changed_values(earlier, later) <= PATCHED.get(later, set()), f"{later} changed a feature's values"

def test_a_patch_fixes_only_features_it_names_and_keeps():
    """List a patch's fixed features only on a patch version, and only features that version has"""
    for patch, fixed in PATCHED.items():
        assert version(patch)[2] > 0 and fixed <= set(PINNED[patch])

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
