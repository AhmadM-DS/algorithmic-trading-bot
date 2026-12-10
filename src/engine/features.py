"""
features.py
Remember which features are failing, so each alerts once when it starts and once when it ends
"""

#Local Imports
from engine.candidates import Candidate
from engine.errors import StrategyFailures
from engine.keys import FeatureKey
from logger import signals_log

FEATURES_LISTED = 10
"""How many features one alert names"""

class FeatureWatch(StrategyFailures):
    """The features failing now, per strategy and ticker"""

    def update(self, candidates: list, tickers: dict) -> list:
        """Record the features of one cycle's signals and return the messages to alert

        Called after the signals were handled, so an alert never delays a sell, and a cycle that loses its connection
        first records nothing and alerts next time. A feature closes when the same strategy and ticker tries it again
        without an error, or silently when a complete build no longer has it or the ticker leaves the strategy's list.

        Parameters:
            candidates (list): The cycle's Candidates
            tickers (dict): {strategy: its tickers} for each strategy that ran

        Returns:
            A list of 0 to 2 messages: newly failing features, then recovered ones
        """
        for strategy, watched in tickers.items():
            self.keep_tickers(strategy, watched)
        for candidate in candidates:
            if candidate.features.complete:
                self._keep_features(candidate)
        outcomes = {FeatureKey(name, candidate.strategy, candidate.signal.ticker): outcome
                    for candidate in candidates for name, outcome in sorted(candidate.features.outcomes.items(),
                                                                            key=lambda item: item[0])}
        errors = {key: outcome for key, outcome in outcomes.items() if isinstance(outcome, Exception)}
        new, recovered = self.change(errors, [key for key in outcomes if key not in errors])
        for key in new:
            signals_log.error(f"Feature {_label(key)} failed", exc_info=errors[key])
        messages = []
        if new:
            count = "1 feature problem" if len(new) == 1 else f"{len(new)} feature problems"
            listed = _listed([f"{_label(key)}: {_text(errors[key])}" for key in new])
            messages.append(f"{count}: {listed}. Each is left out of its signal's features.")
        if recovered:
            messages.append(f"Features work again: {_listed([_label(key) for key in recovered])}.")
        return messages

    def _keep_features(self, candidate: Candidate):
        """Close the failures on a signal's strategy and ticker of features it no longer has"""
        place, names = (candidate.strategy, candidate.signal.ticker), candidate.features.outcomes
        self.close(lambda key: (key.strategy, key.ticker) == place and key.name not in names)

def _label(key: FeatureKey) -> str:
    """Return "gap on AAPL (momentum)" for a feature's key"""
    return f"{key.name} on {key.ticker} ({key.strategy})"

def _text(error: Exception) -> str:
    """Return "ErrorType: text" cut to 150 characters, or just the type when the error's own text can't be read"""
    kind = type(error).__name__
    try:
        return f"{kind}: {str(error)[:150]}"
    except Exception:
        return kind

def _listed(items: list) -> str:
    """Return the first FEATURES_LISTED items and how many more there are"""
    more = len(items) - FEATURES_LISTED
    return "; ".join(items[:FEATURES_LISTED] + ([f"and {more} more in signals.log"] if more > 0 else []))
