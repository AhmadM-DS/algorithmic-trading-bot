"""
test_engine_features.py
Unit tests for the feature watch: one alert when a feature starts failing on a strategy's ticker, one when it recovers
"""

#Third Party Libraries
import pytest

#Local Imports
from engine.candidates import Candidate
from engine.features import FeatureWatch
from ml import FeatureSet
from strategies import Signal

BROKEN = ZeroDivisionError("division by zero")
"""A shared feature's bug"""

class UnprintableError(Exception):
    """An error whose own text can't be read"""

    def __str__(self):
        raise RuntimeError("no text")

def signal(strategy: str = "buyer", ticker: str = "AAPL", version: str | None = "1.0.0", **outcomes) -> Candidate:
    """A strategy's buy of ticker whose features came out as given: a number, None or an error; no version means
    they weren't all built"""
    made = Signal(side="buy", time_frame="15Min", holding_type="day", entry_price=10.0, stop_price=9.8,
                  target_price=10.4, reason="test", strategy_version="1.0.0", ticker=ticker, features={})
    return Candidate(strategy, 1, made, FeatureSet(outcomes, version))

def update(watch: FeatureWatch, *candidates, tickers=("AAPL", "MSFT", "TSLA")) -> list:
    """Report one cycle's signals, each strategy watching tickers"""
    return watch.update(list(candidates), {candidate.strategy: set(tickers) for candidate in candidates})

@pytest.fixture
def watch() -> FeatureWatch:
    """A watch on which gap already fails for buyer's AAPL"""
    failing = FeatureWatch()
    update(failing, signal(gap=BROKEN))
    return failing

def test_first_failure_names_the_feature_ticker_strategy_and_error():
    """Say what failed, where and why, and that it's left out of the signal's features"""
    messages = update(FeatureWatch(), signal(gap=BROKEN, weekday=1.0))

    assert messages == ["1 feature problem: gap on AAPL (buyer): ZeroDivisionError: division by zero. Each is left out "
                        "of its signal's features."]

def test_same_failure_next_cycle_sends_nothing(watch):
    """Alert once, not on every signal"""
    assert update(watch, signal(gap=BROKEN)) == []

def test_failing_feature_that_works_again_sends_one_recovery(watch):
    """Say the feature works again on the ticker it failed on"""
    assert update(watch, signal(gap=0.1)) == ["Features work again: gap on AAPL (buyer)."]

def test_missing_value_counts_as_working(watch):
    """Close a failure when the feature ran and had no value, which is normal"""
    assert update(watch, signal(gap=None)) == ["Features work again: gap on AAPL (buyer)."]

def test_recovered_feature_sends_nothing_more(watch):
    """Send a recovery once, not while the feature keeps working"""
    update(watch, signal(gap=0.1))

    assert update(watch, signal(gap=0.1)) == []

def test_feature_that_breaks_again_after_recovering_alerts_again(watch):
    """Alert the next break of a feature that had recovered"""
    update(watch, signal(gap=0.1))

    assert len(update(watch, signal(gap=BROKEN))) == 1

def test_working_on_another_ticker_does_not_close_a_failure(watch):
    """Keep AAPL's failure open while MSFT runs the feature cleanly"""
    assert update(watch, signal(ticker="MSFT", gap=0.1)) == []

def test_working_in_another_strategy_does_not_close_a_failure(watch):
    """Keep buyer's failure open while other runs the feature cleanly on the same ticker"""
    assert update(watch, signal(strategy="other", gap=0.1)) == []

def test_signal_whose_features_were_not_all_tried_does_not_close_a_failure(watch):
    """Keep a failure open when the build broke before that feature was tried"""
    update(watch, signal(version=None, weekday=1.0))

    assert update(watch, signal(gap=BROKEN)) == []

def test_feature_a_complete_build_no_longer_has_closes_silently(watch):
    """Send nothing when the strategy stops sending a failing feature, and alert it again if it returns failing"""
    left = update(watch, signal(weekday=1.0))

    assert (left, len(update(watch, signal(gap=BROKEN)))) == ([], 1)

@pytest.mark.parametrize("other", [{"ticker": "MSFT"}, {"strategy": "other"}])
def test_complete_build_closes_only_its_own_strategy_and_ticker(watch, other):
    """Keep buyer's AAPL failure when another ticker's or strategy's build doesn't have that feature"""
    update(watch, signal(weekday=1.0, **other))

    assert update(watch, signal(gap=BROKEN)) == []

def test_failing_feature_that_spreads_alerts_only_the_new_tickers(watch):
    """Name the newly failing tickers in one message when a failing feature breaks on more"""
    messages = update(watch, signal(gap=BROKEN), signal(ticker="MSFT", gap=BROKEN), signal(ticker="TSLA", gap=BROKEN))

    assert messages == ["2 feature problems: gap on MSFT (buyer): ZeroDivisionError: division by zero; gap on TSLA "
                        "(buyer): ZeroDivisionError: division by zero. Each is left out of its signal's features."]

def test_each_new_failure_is_logged_with_its_error(caplog):
    """Log every newly failing feature with its traceback, however many the alert names"""
    update(FeatureWatch(), *(signal(ticker=ticker, gap=BROKEN) for ticker in ("AAPL", "MSFT")))

    assert [record.exc_info[1] for record in caplog.records if record.exc_info] == [BROKEN, BROKEN]

def test_ticker_off_the_list_closes_its_failure_silently(watch):
    """Send nothing when the failing ticker leaves the strategy's list"""
    assert update(watch, signal(ticker="MSFT", gap=0.1), tickers=("MSFT",)) == []

def test_ticker_that_returns_failing_alerts_again(watch):
    """Alert a ticker that left the list and came back still failing"""
    update(watch, signal(ticker="MSFT", gap=0.1), tickers=("MSFT",))

    assert len(update(watch, signal(gap=BROKEN))) == 1

def test_strategy_that_did_not_run_keeps_its_failures(watch):
    """Keep a failure of a strategy that wasn't due this cycle"""
    update(watch, signal(strategy="other", gap=0.1), tickers=("MSFT",))

    assert update(watch, signal(gap=BROKEN)) == []

def test_retired_strategy_failures_are_closed(watch):
    """Forget the failures of a strategy that no longer runs, so it alerts again if it returns"""
    watch.forget_others({"other"})

    assert len(update(watch, signal(gap=BROKEN))) == 1

def test_active_strategy_failures_survive_a_retirement(watch):
    """Keep an active strategy's failures when another retires"""
    watch.forget_others({"buyer"})

    assert update(watch, signal(gap=BROKEN)) == []

def test_failure_and_recovery_in_one_cycle_give_two_messages(watch):
    """Send the new failure and the recovery as two messages, failure first"""
    messages = update(watch, signal(gap=0.1, weekday=BROKEN))

    assert [message.split(":")[0] for message in messages] == ["1 feature problem", "Features work again"]

def test_alert_names_ten_problems_and_counts_the_rest():
    """Send one message however many features break"""
    [message] = update(FeatureWatch(), signal(**{f"f_{number:02d}": BROKEN for number in range(13)}))

    assert message.startswith("13 feature problems: f_00 on") and "f_09 on" in message and "f_10 on" not in message
    assert message.endswith("; and 3 more in signals.log. Each is left out of its signal's features.")

def test_long_error_text_is_cut():
    """Keep one feature's long error from filling the alert"""
    [message] = update(FeatureWatch(), signal(gap=ValueError("x" * 5000)))

    assert len(message) < 300

def test_error_that_cannot_be_printed_is_named_by_its_type():
    """Name the error's type when its own text raises"""
    [message] = update(FeatureWatch(), signal(gap=UnprintableError()))

    assert message == ("1 feature problem: gap on AAPL (buyer): UnprintableError. Each is left out of its signal's "
                       "features.")
