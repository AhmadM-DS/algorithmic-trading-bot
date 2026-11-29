"""
test_engine_errors.py
Unit tests for the error watch: one alert when a strategy starts failing on a ticker, one when it recovers
"""

#Local Imports
from engine.errors import ErrorWatch

def test_first_failures_give_one_message_naming_each_ticker_and_error():
    """Group a strategy's new failures into one message, tickers in order, each with its error"""
    watch = ErrorWatch()

    messages = watch.update("momentum", tickers={"AAPL", "MSFT", "TSLA"},
                            failed={"MSFT": "KeyError: 'close'", "AAPL": "ValueError: bad candle"}, clean={"TSLA"})

    assert messages == ["momentum failed on 2 tickers: AAPL (ValueError: bad candle), MSFT (KeyError: 'close'). "
                        "Its other tickers still run."]

def test_same_failure_next_cycle_sends_nothing():
    """Alert once per failure, not every cycle it keeps failing"""
    watch = ErrorWatch()
    watch.update("momentum", tickers={"AAPL"}, failed={"AAPL": "ValueError: bad candle"}, clean=set())

    messages = watch.update("momentum", tickers={"AAPL"}, failed={"AAPL": "ValueError: bad candle"}, clean=set())

    assert messages == []

def test_failing_ticker_that_runs_cleanly_sends_one_recovery():
    """Send one recovery message once a failing ticker runs cleanly again"""
    watch = ErrorWatch()
    watch.update("momentum", tickers={"AAPL"}, failed={"AAPL": "ValueError: bad candle"}, clean=set())

    messages = watch.update("momentum", tickers={"AAPL"}, failed={}, clean={"AAPL"})

    assert messages == ["momentum recovered on 1 ticker: AAPL."]

def test_failing_ticker_that_leaves_the_list_closes_without_a_message():
    """Close a failure silently when its ticker leaves the strategy's list, and alert again if it returns failing"""
    watch = ErrorWatch()
    watch.update("momentum", tickers={"AAPL"}, failed={"AAPL": "ValueError: bad candle"}, clean=set())

    left = watch.update("momentum", tickers={"MSFT"}, failed={}, clean={"MSFT"})
    back = watch.update("momentum", tickers={"AAPL"}, failed={"AAPL": "ValueError: bad candle"}, clean=set())

    assert (left, back) == ([], ["momentum failed on 1 ticker: AAPL (ValueError: bad candle). "
                                 "Its other tickers still run."])

def test_one_strategy_running_cleanly_does_not_recover_another():
    """Keep each strategy's failures apart: breakout running AAPL cleanly leaves momentum's AAPL failure open"""
    watch = ErrorWatch()
    watch.update("momentum", tickers={"AAPL"}, failed={"AAPL": "ValueError: bad candle"}, clean=set())

    other = watch.update("breakout", tickers={"MSFT"}, failed={}, clean={"MSFT"})
    same_ticker = watch.update("breakout", tickers={"AAPL"}, failed={}, clean={"AAPL"})
    own = watch.update("momentum", tickers={"AAPL"}, failed={}, clean={"AAPL"})

    assert (other, same_ticker, own) == ([], [], ["momentum recovered on 1 ticker: AAPL."])

def test_new_failure_and_recovery_in_one_cycle_give_two_messages():
    """Send the new failure and the recovery as two messages, failure first"""
    watch = ErrorWatch()
    watch.update("momentum", tickers={"AAPL", "MSFT"}, failed={"AAPL": "ValueError: bad candle"}, clean={"MSFT"})

    messages = watch.update("momentum", tickers={"AAPL", "MSFT"}, failed={"MSFT": "KeyError: 'close'"},
                            clean={"AAPL"})

    assert messages == ["momentum failed on 1 ticker: MSFT (KeyError: 'close'). Its other tickers still run.",
                        "momentum recovered on 1 ticker: AAPL."]
