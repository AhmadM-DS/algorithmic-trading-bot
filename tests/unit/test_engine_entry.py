"""
test_engine_entry.py
Unit tests for the entry slot in the engine: scoring one buy, and the watch that alerts once when the entry model
starts failing and once when it scores a buy again
"""

#Local Imports
from engine.candidates import Candidate
from engine.entry import EntryWatch, score
from engine.review import ReviewRun
from ml import FeatureSet, PassAll
from strategies import Signal

BUY = Candidate("buyer", 1, Signal(side="buy", time_frame="15Min", holding_type="day", entry_price=10.0,
                                   stop_price=9.8, target_price=10.4, reason="test", strategy_version="1.0.0",
                                   ticker="AAPL", features={}), FeatureSet({"entry_price": 10.0}, "1.0.0"))
"""A buy with one feature"""

class Broken:
    """An entry model whose file is missing"""
    NAME = "broken"
    VERSION = "1.0.0"

    def predict(self, signal, features):
        raise FileNotFoundError("models/broken.pkl")

def scored(model, count: int = 1) -> ReviewRun:
    """A review run that scored count buys with model"""
    result = ReviewRun()
    for _ in range(count):
        score(BUY, model, result)
    return result

def test_score_puts_the_verdict_on_the_buy_and_counts_it():
    """Prove a scored buy carries the entry model's verdict and the run counts it, with no error"""
    result = ReviewRun()

    candidate = score(BUY, PassAll(), result)

    assert (candidate.verdict.model_version, result.scored, result.errors, result.entry_model_errors) == (
        "pass_all 1.0.0", 1, 0, [])

def test_score_with_no_model_leaves_the_buy_alone():
    """Prove a review with no entry model (None) scores nothing"""
    result = ReviewRun()
    assert (score(BUY, None, result), result.scored) == (BUY, 0)

def test_score_counts_a_failing_models_error():
    """Prove a model error is counted as an error of the run and kept for the alert"""
    result = scored(Broken())
    assert (result.errors, [type(error) for error in result.entry_model_errors]) == (1, [FileNotFoundError])

def test_watch_alerts_once_while_failing_and_once_when_it_scores_again():
    """Prove one alert naming the model and the error, none while it keeps failing, one when a buy is scored again"""
    watch = EntryWatch()

    first = watch.update(scored(Broken()), "broken")
    again = watch.update(scored(Broken(), 2), "broken")
    back = watch.update(scored(PassAll()), "pass_all")

    assert len(first) == 1 and "broken" in first[0] and "models/broken.pkl" in first[0]
    assert (again, len(back)) == ([], 1)
    assert "works again" in back[0]

def test_watch_changes_nothing_when_no_buy_was_scored():
    """Prove a cycle that scored no buy (none came, or the review never ran) neither alerts nor recovers"""
    watch = EntryWatch()
    watch.update(scored(Broken()), "broken")

    assert (watch.update(ReviewRun(), "broken"), watch.update(None, "broken")) == ([], [])
    assert watch.update(scored(PassAll()), "pass_all") != []
