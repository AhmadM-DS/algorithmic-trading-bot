"""
test_ml_features.py
Unit tests for the shared feature builder: what it saves for each signal, and what it does with bad values
"""

#Standard Library
from dataclasses import replace
from datetime import datetime, timezone

#Third Party Libraries
import numpy as np
import pandas as pd
import pytest

#Local Imports
from ml import FEATURE_VERSION, BotInputs, FeatureSet, MarketInputs, build_features, feature_candles, features
from ml.features import Feature
from strategies import Signal

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
"""10:00 New York on a Tuesday"""

BUY = Signal(side="buy", time_frame="15Min", holding_type="day", entry_price=10.0, stop_price=9.8, target_price=10.4,
             reason="test", strategy_version="1.0.0", ticker="AAPL", features={})
"""A day-trade buy with no strategy features"""

CANDLES = pd.DataFrame({"timestamp": pd.date_range("2026-12-01 14:30", periods=2, freq="15min", tz="UTC"),
                        "open": [9.9, 10.0], "high": [10.1, 10.2], "low": [9.8, 9.9], "close": [10.0, 10.1],
                        "volume": [1000, 1200]})
"""Two closed 15Min candles before NOW"""

SELL = Signal(side="sell", time_frame="15Min", holding_type="day", entry_price=None, stop_price=None,
              target_price=None, reason="test", strategy_version="1.0.0", ticker="AAPL", features={})
"""A sell whose entry price was dropped as unusable"""

GROUPS = {"the feature builder", "strategy.(features)", "strategy.(names)"}
"""The checks every build makes besides the features themselves"""

def market(candles: pd.DataFrame = CANDLES, asset_class: str = "stock",
           spy: pd.DataFrame | None = None) -> MarketInputs:
    """Build MarketInputs for AAPL's 15Min candles at NOW, a popular ticker with no risk snapshot"""
    return MarketInputs(ticker="AAPL", time_frame="15Min", holding_type="day", candles=candles, market_candles=spy,
                        bot=None, watchlist_source="popular", now=NOW, calendar={}, asset_class=asset_class)

def strategy_signal(strategy_features) -> Signal:
    """Return BUY carrying the given strategy features"""
    return replace(BUY, features=strategy_features)

class UnprintableName:
    """A feature name that can't be turned into text"""

    def __str__(self):
        raise RuntimeError("no text")

    __repr__ = __str__

class BrokenDict(dict):
    """Strategy features that can't be read"""

    def items(self):
        raise RuntimeError("no items")

    __iter__ = items

def test_buy_saves_its_entry_price():
    """Save the price the buy was based on as the entry_price feature"""
    result = build_features(BUY, market())

    assert result.values["entry_price"] == pytest.approx(10.0)

def test_sell_with_no_entry_price_saves_no_entry_price():
    """Leave entry_price out for a sell that has none, so the wide view shows NULL"""
    result = build_features(SELL, market())

    assert "entry_price" not in result.values

@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), -float("inf"), np.nan])
def test_missing_or_infinite_value_is_left_out(use_features, value):
    """Leave out a value that is missing or can't go into a FLOAT column, without calling it a problem"""
    use_features({"odd": lambda _: value, "fine": lambda _: 1.5})

    result = build_features(BUY, market())

    assert (result.values, result.problems) == ({"fine": 1.5}, {})

def test_pandas_missing_value_is_left_out(use_features):
    """Treat pandas' NA like None, since nullable columns return it"""
    use_features({"odd": lambda _: pd.NA})

    result = build_features(BUY, market())

    assert (result.values, result.problems) == ({}, {})

@pytest.mark.parametrize("value, saved", [(True, 1.0), (False, 0.0), (np.True_, 1.0), (np.False_, 0.0)])
def test_yes_or_no_is_saved_as_one_or_zero(use_features, value, saved):
    """Save a yes / no feature as 1.0 / 0.0"""
    use_features({"flag": lambda _: value})

    result = build_features(BUY, market())

    assert result.values == {"flag": saved}

@pytest.mark.parametrize("value", [3, np.int64(3), np.float32(3.0)])
def test_numpy_or_whole_number_is_saved_as_float(use_features, value):
    """Save ints and numpy numbers as plain floats"""
    use_features({"count": lambda _: value})

    result = build_features(BUY, market())

    assert type(result.values["count"]) is float and result.values["count"] == pytest.approx(3.0)

@pytest.mark.parametrize("value", ["1.5", "bull_flag", [1.0], {"a": 1}])
def test_value_that_is_not_a_number_is_a_problem(use_features, value):
    """Report text or a container as a problem instead of saving it, even text float() could read"""
    use_features({"odd": lambda _: value, "fine": lambda _: 1.5})

    result = build_features(BUY, market())

    assert result.values == {"fine": 1.5}
    assert isinstance(result.problems["odd"], TypeError)

def test_feature_that_raises_is_a_problem_and_the_rest_still_run(use_features):
    """Keep the error of a broken feature and still calculate the ones after it"""
    def broken(_):
        return 1 / 0
    use_features({"broken": broken, "fine": lambda _: 1.5})

    result = build_features(BUY, market())

    assert result.values == {"fine": 1.5}
    assert isinstance(result.problems["broken"], ZeroDivisionError)

def test_outcomes_name_every_shared_feature_that_ran(use_features):
    """List each shared feature that ran, whatever it returned, so a recovery is only judged on features that ran"""
    use_features({"broken": lambda _: 1 / 0, "missing": lambda _: None, "fine": lambda _: 1.5})

    result = build_features(BUY, market())

    assert set(result.outcomes) == GROUPS | {"broken", "missing", "fine"}

def test_outcomes_name_the_strategy_features_that_were_sent(use_features):
    """List each strategy feature the signal carried, good or bad, so one it didn't carry is never closed"""
    use_features({})

    result = build_features(strategy_signal({"ema_20": 9.95, "pattern": "bull_flag"}), market())

    assert set(result.outcomes) == GROUPS | {"strategy.ema_20", "strategy.pattern"}

def test_signal_feature_reads_the_signal_and_the_market(monkeypatch):
    """Hand a feature that reads the signal both the signal and its candles; the others get the market only"""
    monkeypatch.setattr(features, "FEATURES", {"stock": {
        "both": Feature(lambda signal, inputs: signal.entry_price + inputs.candles["close"].iloc[-1], candles=1,
                        reads_signal=True),
        "market": Feature(lambda inputs: inputs.candles["close"].iloc[-1], candles=1)}})

    assert build_features(BUY, market()).values == {"both": pytest.approx(20.1), "market": pytest.approx(10.1)}

def test_feature_sees_only_the_newest_candles_it_reads(monkeypatch):
    """Give each feature its own newest `candles` rows, however many the caller fetched"""
    seen = {}
    def remember(name):
        def feature(feature_inputs):
            seen[name] = feature_inputs.candles["close"].tolist()
        return feature
    monkeypatch.setattr(features, "FEATURES", {"stock": {"one": Feature(remember("one"), candles=1),
                                                         "none": Feature(remember("none"), candles=0)}})

    build_features(BUY, market())

    assert seen == {"one": [10.1], "none": []}

def test_feature_sees_only_the_newest_spy_candles_it_reads(monkeypatch):
    """Cut SPY's candles to the feature's count too, as the feature's own copy"""
    spy = CANDLES.assign(close=[400.0, 401.0])
    seen = []
    def remember(feature_inputs):
        seen.append(feature_inputs.market_candles["close"].tolist())
        feature_inputs.market_candles.loc[:, "close"] = 0.0
    monkeypatch.setattr(features, "FEATURES", {"stock": {"one": Feature(remember, candles=1)}})

    build_features(BUY, market(spy=spy))

    assert (seen, spy["close"].tolist()) == ([[401.0]], [400.0, 401.0])

def test_feature_that_changes_its_candles_does_not_change_the_next_ones(use_features):
    """Hand each feature its own copy, so one feature's edits never reach another or the caller"""
    def overwrite(feature_inputs):
        feature_inputs.candles.loc[:, "close"] = 0.0
    use_features({"overwrite": overwrite, "last_close": lambda i: i.candles["close"].iloc[-1]}, candles=2)
    original = CANDLES.copy()

    result = build_features(BUY, market())

    assert result.values == {"last_close": pytest.approx(10.1)}
    pd.testing.assert_frame_equal(CANDLES, original)

def test_strategy_features_are_saved_with_their_prefix(use_features):
    """Save the strategy's own features under strategy., cleaned like the shared ones"""
    use_features({})

    result = build_features(strategy_signal({"ema_20": 9.95, "bull_flag": True, "flag_low": None}), market())

    assert (result.values, result.problems) == ({"strategy.ema_20": 9.95, "strategy.bull_flag": 1.0}, {})

def test_strategy_feature_name_that_fills_the_column_is_saved(use_features):
    """Accept a name that, with its prefix, is exactly 50 characters"""
    use_features({})
    name = "n" * (50 - len("strategy."))

    result = build_features(strategy_signal({name: 1.0}), market())

    assert result.values == {f"strategy.{name}": 1.0}

@pytest.mark.parametrize("value", ["bull_flag", 10 ** 400])
def test_bad_strategy_feature_value_is_a_problem_and_the_signal_keeps_the_rest(use_features, value):
    """Drop a strategy feature whose value isn't a number the column holds, and keep the rest"""
    use_features({"fine": lambda _: 1.5})

    result = build_features(strategy_signal({"pattern": value, "ema_20": 9.95}), market())

    assert result.values == {"fine": 1.5, "strategy.ema_20": 9.95}
    assert list(result.problems) == ["strategy.pattern"]

@pytest.mark.parametrize("name", ["n" * 42, 20, "EMA_50", "ema_50 ", "", "\u00e9ma", UnprintableName()])
def test_bad_strategy_feature_name_is_a_problem_and_the_signal_keeps_the_rest(use_features, name):
    """Drop a strategy feature whose name the column can't hold or the database would mix up, and keep the rest"""
    use_features({"fine": lambda _: 1.5})

    result = build_features(strategy_signal({name: 1.0, "ema_20": 9.95}), market())

    assert result.values == {"fine": 1.5, "strategy.ema_20": 9.95}
    assert list(result.problems) == ["strategy.(names)"]

def test_number_and_text_spelling_the_same_name_are_told_apart(use_features):
    """Save the text name "20" though the number 20 beside it is refused"""
    use_features({})

    result = build_features(strategy_signal({20: 1.0, "20": 2.0}), market())

    assert (result.values, list(result.problems)) == ({"strategy.20": 2.0}, ["strategy.(names)"])

def test_feature_with_a_bad_candle_count_is_a_problem_and_the_rest_still_run(monkeypatch):
    """Keep the other features when one's candles can't be cut"""
    monkeypatch.setattr(features, "FEATURES", {"stock": {"bad": Feature(lambda _: 1.0, candles="x"),
                                                         "fine": Feature(lambda _: 1.5, candles=0)}})

    result = build_features(BUY, market())

    assert (result.values, list(result.problems)) == ({"fine": 1.5}, ["bad"])

def test_asset_class_with_no_features_is_a_problem_and_keeps_strategy_features():
    """Report an asset class with no feature set instead of failing, and still save the strategy's features"""
    result = build_features(strategy_signal({"ema_20": 9.95}), market(asset_class="option"))

    assert result.values == {"strategy.ema_20": 9.95}
    assert isinstance(result.problems["the asset class"], ValueError)

def test_strategy_features_that_are_not_a_dict_are_a_problem(use_features):
    """Report strategy features that aren't a dict, and still save the shared ones"""
    use_features({"fine": lambda _: 1.5})

    result = build_features(strategy_signal([("ema_20", 9.95)]), market())

    assert result.values == {"fine": 1.5}
    assert isinstance(result.problems["strategy.(features)"], TypeError)

def test_features_that_are_not_a_dict_say_nothing_about_their_names():
    """Leave the names untried when there are none to read, so a bad-names failure stays open"""
    result = build_features(strategy_signal([("ema_20", 9.95)]), market())

    assert "strategy.(names)" not in result.outcomes

def test_built_features_carry_the_feature_version():
    """Stamp the features with the version that calculated them"""
    assert build_features(BUY, market()).version == FEATURE_VERSION

@pytest.mark.parametrize("registry, strategy_features", [({"stock": None}, {}), ({"stock": {}}, BrokenDict(a=1.0))])
def test_bug_in_the_builder_is_a_problem_with_no_features_and_no_version(monkeypatch, registry, strategy_features):
    """Never raise: a bug outside any one feature gives no values, no version and the error"""
    monkeypatch.setattr(features, "FEATURES", registry)

    result = build_features(strategy_signal(strategy_features), market())

    assert (result.values, result.version, list(result.problems)) == ({}, None, ["the feature builder"])

def test_candles_that_cannot_be_read_never_raise():
    """Report each feature that reads candles as a problem when there are no candles at all"""
    result = build_features(BUY, market(candles=None))

    assert "gap" in result.problems

def test_returned_error_is_a_problem_not_a_value(use_features):
    """Refuse an error a feature returns instead of raising"""
    use_features({"odd": lambda _: ValueError("returned")})

    assert isinstance(build_features(BUY, market()).problems["odd"], TypeError)

def test_feature_candles_is_the_most_any_feature_of_the_asset_class_reads(monkeypatch):
    """Keep each asset class's need apart: options features must not lengthen a stock fetch"""
    monkeypatch.setattr(features, "FEATURES", {"stock": {"a": Feature(None, candles=3), "b": Feature(None, candles=7)},
                                               "option": {"c": Feature(None, candles=90)}})

    assert (feature_candles("stock"), feature_candles("option")) == (7, 90)

def test_asset_class_with_no_features_needs_no_candles():
    """Ask for nothing extra when an asset class has no features"""
    assert feature_candles("bond") == 0

def test_local_now_is_new_york_time():
    """Give 15:00 UTC in winter as 10:00 New York"""
    assert (market().local_now.hour, market().local_now.utcoffset().total_seconds()) == (10, -5 * 3600)

def test_feature_with_a_bad_candle_count_never_stops_the_fetch(monkeypatch):
    """Size the fetch from the other features, since the builder already reports the bad one as a problem"""
    monkeypatch.setattr(features, "FEATURES", {"stock": {"bad": Feature(None, candles="x"),
                                                         "fine": Feature(None, candles=7)}})

    assert feature_candles("stock") == 7

def test_build_that_tried_every_feature_is_complete(use_features):
    """Call a build complete even when a feature in it broke, since it was tried"""
    use_features({"broken": lambda _: 1 / 0})

    assert build_features(strategy_signal({"ema_20": "text"}), market()).complete

def test_build_with_unreadable_strategy_features_is_not_complete(use_features):
    """Don't call a build complete when the strategy's features couldn't be looked at"""
    use_features({"fine": lambda _: 1.5})

    assert not build_features(strategy_signal(["ema_20"]), market()).complete

def test_build_of_an_asset_class_with_no_features_is_not_complete():
    """Don't call a build complete when there was no feature list to try"""
    assert not build_features(BUY, market(asset_class="option")).complete

def test_build_that_broke_is_not_complete():
    """Don't call a build complete when the builder itself broke"""
    assert not build_features(strategy_signal(BrokenDict(a=1.0)), market()).complete

def test_features_never_built_are_not_complete():
    """Don't call an empty FeatureSet complete"""
    assert not FeatureSet().complete

def test_unknown_watchlist_source_is_refused():
    """Refuse a misspelled source, which would otherwise read as "held" (neither screened nor popular)"""
    with pytest.raises(ValueError, match="screend"):
        replace(market(), watchlist_source="screend")

def test_holding_type_that_cannot_be_looked_up_costs_only_its_feature():
    """Report strategy_pnl_today as a problem for a holding type the P/L can't be looked up by, and keep the rest"""
    bot = BotInputs(open_positions=1, strategy_mode="live", strategy_open_positions=0, strategy_daily_pnl={},
                    strategy_budget=100.0)

    result = build_features(BUY, replace(market(), holding_type=["day"], bot=bot))

    assert (list(result.problems), result.values["open_positions"]) == (["strategy_pnl_today"], 1.0)
