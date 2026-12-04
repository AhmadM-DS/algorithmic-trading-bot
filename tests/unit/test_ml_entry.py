"""
test_ml_entry.py
Unit tests for the entry slot: what each entry model's answer becomes, and that a failing model never stops a buy
"""

#Third Party Libraries
import pytest

#Local Imports
from ml import ENTRY_MODELS, FeatureSet, screen_entry
from strategies import Signal

BUY = Signal(side="buy", time_frame="15Min", holding_type="day", entry_price=10.0, stop_price=9.8, target_price=10.4,
             reason="test", strategy_version="1.0.0", ticker="AAPL", features={})
"""A day-trade buy"""
FEATURES = FeatureSet({"entry_price": 10.0, "rr_ratio": 2.0}, "1.0.0")
"""Two built features"""

def test_pass_all_passes_every_signal_and_names_itself():
    """Prove the empty slot passes a buy with no probability and saves who decided"""
    verdict = screen_entry(BUY, FEATURES, ENTRY_MODELS["pass_all"]())
    assert (verdict.passed, verdict.probability, verdict.model_version, verdict.error) == (True, None,
                                                                                          "pass_all 1.0.0", None)

class Model:
    """A test model that answers what it's told and remembers the features it saw"""
    NAME = "test_model"
    VERSION = "2.1.0"

    def __init__(self, answer=(False, 0.3), error: Exception | None = None):
        self.answer, self.error, self.seen = answer, error, None

    def predict(self, signal: Signal, features: dict) -> tuple:
        """Return the answer, or raise the error"""
        self.seen = features
        if self.error is not None:
            raise self.error
        return self.answer

def test_model_can_fail_a_buy_and_its_probability_is_kept():
    """Prove a buy the model rejects doesn't pass, with the model's probability and version"""
    verdict = screen_entry(BUY, FEATURES, Model())
    assert (verdict.passed, verdict.probability, verdict.model_version) == (False, 0.3, "test_model 2.1.0")

def test_model_sees_the_signals_feature_values():
    """Prove the model is given the saved feature values by name"""
    model = Model()
    screen_entry(BUY, FEATURES, model)
    assert model.seen == {"entry_price": 10.0, "rr_ratio": 2.0}

def test_model_that_raises_passes_the_signal_with_no_version_and_keeps_the_error():
    """Prove a crashing model never stops a signal, and an empty model_version marks the failure"""
    error = RuntimeError("model file missing")
    verdict = screen_entry(BUY, FEATURES, Model(error=error))
    assert (verdict.passed, verdict.probability, verdict.model_version, verdict.error) == (True, None, None, error)

@pytest.mark.parametrize("answer", [(1, 0.3), (False, 1.5), (False, -0.1), (False, float("nan")), (False, "0.3"),
                                    (False, True), None, (False,)])
def test_model_answer_that_cant_be_saved_counts_as_a_failure(answer):
    """Prove an answer that isn't (bool, probability from 0 to 1 or None) passes the signal as a failure"""
    verdict = screen_entry(BUY, FEATURES, Model(answer=answer))
    assert (verdict.passed, verdict.probability, verdict.model_version) == (True, None, None)
    assert isinstance(verdict.error, ValueError)

def test_model_version_too_long_for_its_column_counts_as_a_failure():
    """Prove a model whose name and version don't fit signals.model_version (20) passes the signal as a failure"""
    model = Model()
    model.NAME = "a_very_long_model_name"
    verdict = screen_entry(BUY, FEATURES, model)
    assert (verdict.passed, verdict.model_version) == (True, None)
    assert isinstance(verdict.error, ValueError)
