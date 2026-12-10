"""
builder.py
Build the features of one signal from its decision-time inputs
"""

#Standard Library
from dataclasses import dataclass, field, replace
import math
import numbers
import re
import reprlib

#Third Party Libraries
import numpy as np
import pandas as pd

#Local Imports
from ml import features
from ml.inputs import MarketInputs
from strategies import Signal

NAME_LENGTH = 50
"""The size of signal_features.name"""
STRATEGY_PREFIX = "strategy."
STRATEGY_NAME = re.compile(rf"[a-z0-9_]{{1,{NAME_LENGTH - len(STRATEGY_PREFIX)}}}")
"""The database sees EMA_20, ema_20 and "ema_20 " as one name, so only one spelling is allowed"""

BUILDER = "the feature builder"
NO_FEATURE_LIST = "the asset class"
NOT_A_DICT = f"{STRATEGY_PREFIX}(features)"
BAD_NAMES = f"{STRATEGY_PREFIX}(names)"
"""The outcomes that aren't one feature's; no feature can have these names"""

@dataclass(frozen=True)
class FeatureSet:
    """The features of one signal: each name's float, None or error, and the FEATURE_VERSION (None if not built)"""
    outcomes: dict = field(default_factory=dict)
    version: str | None = None

    @property
    def values(self) -> dict:
        """Return what gets saved

        Returns:
            {name: float}
        """
        return {name: value for name, value in self.outcomes.items() if isinstance(value, float)}

    @property
    def problems(self) -> dict:
        """Return what couldn't be calculated

        Returns:
            {name: error}
        """
        return {name: error for name, error in self.outcomes.items() if isinstance(error, Exception)}

    @property
    def complete(self) -> bool:
        """Check whether every feature there is was tried, so one that isn't here no longer exists

        Returns:
            True when every feature was tried
        """
        return self.version is not None and not {NO_FEATURE_LIST, NOT_A_DICT} & set(self.problems)

def build_features(signal: Signal, inputs: MarketInputs) -> FeatureSet:
    """Calculate every feature of the asset class, then add the strategy's own features

    Never raises: a feature's error is its own outcome and the rest still run; a bug in the builder itself gives a
    FeatureSet with no values and no version.

    Parameters:
        signal (Signal): The signal the features describe
        inputs (MarketInputs): What was known when it fired

    Returns:
        The FeatureSet
    """
    try:
        outcomes = {BUILDER: None, **_shared(signal, inputs), **_strategy_own(signal.features)}
    except Exception as error:
        return FeatureSet({BUILDER: error})
    return FeatureSet(outcomes, features.FEATURE_VERSION)

def _shared(signal: Signal, inputs: MarketInputs) -> dict:
    """Return the outcome of every feature of the asset class"""
    if inputs.asset_class not in features.FEATURES:
        return {NO_FEATURE_LIST: ValueError(f"No features for asset class {inputs.asset_class!r}. Expected one of "
                                            f"{list(features.FEATURES)}")}
    return {name: _attempt(_calculate, feature, signal, inputs)
            for name, feature in features.FEATURES[inputs.asset_class].items()}

def _calculate(feature: features.Feature, signal: Signal, inputs: MarketInputs) -> float | None:
    """Return one feature's value, from its own copy of only the newest candles it reads"""
    own = replace(inputs, candles=_newest(inputs.candles, feature.candles),
                  market_candles=_newest(inputs.market_candles, feature.candles))
    return _clean(feature.function(signal, own) if feature.reads_signal else feature.function(own))

def _newest(candles: pd.DataFrame | None, count: int) -> pd.DataFrame | None:
    """Return a copy of only the newest count candles; None for None"""
    return None if candles is None else candles.tail(count).reset_index(drop=True).copy()

def _strategy_own(strategy_features) -> dict:
    """Return the outcome of each feature the strategy sent, under STRATEGY_PREFIX, and of its bad names together"""
    if not isinstance(strategy_features, dict):
        return {NOT_A_DICT: TypeError(f"Strategy features are a {type(strategy_features).__name__}. Expected a dict "
                                      "of {name: number}")}
    good = {name: value for name, value in strategy_features.items()
            if isinstance(name, str) and STRATEGY_NAME.fullmatch(name)}
    bad = [name for name in strategy_features if name not in good]
    problem = ValueError(f"Bad names {reprlib.repr(bad)}. Expected lowercase letters, digits and _, {NAME_LENGTH} "
                         f"characters at most with {STRATEGY_PREFIX}")
    return {NOT_A_DICT: None, BAD_NAMES: problem if bad else None,
            **{f"{STRATEGY_PREFIX}{name}": _attempt(_clean, value) for name, value in good.items()}}

def _attempt(calculate, *args):
    """Return what calculate returns, or the error it raised"""
    try:
        return calculate(*args)
    except Exception as error:
        return error

def _clean(value) -> float | None:
    """Return value as a float, None when it's missing or not finite; raise TypeError when it isn't a number"""
    if value is None or value is pd.NA:
        return None
    if not isinstance(value, (numbers.Real, np.bool_)):
        raise TypeError(f"{reprlib.repr(value)} is a {type(value).__name__}. Expected a number, True / False or None")
    number = float(value)
    return number if math.isfinite(number) else None
