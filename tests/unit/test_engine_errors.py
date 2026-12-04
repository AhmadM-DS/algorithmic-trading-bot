"""
test_engine_errors.py
Unit tests for the error watch and the data check watch: one alert when something starts failing on a ticker, one when
it recovers
"""

#Local Imports
from engine.errors import DataCheckWatch, ErrorWatch

CHECKED = {"AAPL", "MSFT"}
"""The tickers whose data was checked"""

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

def test_broken_data_checks_give_one_message_naming_each_ticker():
    """Group a time frame's newly failing data checks into one message, tickers in order"""
    watch = DataCheckWatch()

    messages = watch.update("15Min", CHECKED, {"MSFT": "TypeError: bad", "AAPL": "KeyError: 'close'"})

    assert messages == ["15Min data checks failed on 2 tickers: AAPL (KeyError: 'close'), MSFT (TypeError: bad). Those "
                        "tickers are skipped; the others still run."]

def test_data_check_still_failing_sends_nothing():
    """Alert a failing data check once, not every cycle"""
    watch = DataCheckWatch()
    watch.update("15Min", CHECKED, {"MSFT": "TypeError: bad"})

    assert watch.update("15Min", CHECKED, {"MSFT": "TypeError: bad"}) == []

def test_data_checks_recover_once_none_fails():
    """Send one recovery when a time frame's last failing check works again"""
    watch = DataCheckWatch()
    watch.update("15Min", CHECKED, {"MSFT": "TypeError: bad"})

    assert watch.update("15Min", CHECKED, {}) == ["15Min data checks work again."]

def test_data_check_that_recovers_while_another_fails_sends_nothing():
    """Close one ticker silently while another of its time frame still fails"""
    watch = DataCheckWatch()
    watch.update("15Min", CHECKED, {"AAPL": "TypeError: bad", "MSFT": "TypeError: bad"})

    assert watch.update("15Min", CHECKED, {"MSFT": "TypeError: bad"}) == []

def test_other_time_frames_data_checks_stay_failing():
    """Keep 30Min's failure open when every 15Min check works"""
    watch = DataCheckWatch()
    watch.update("30Min", CHECKED, {"MSFT": "TypeError: bad"})

    watch.update("15Min", CHECKED, {})

    assert watch.update("30Min", CHECKED, {"MSFT": "TypeError: bad"}) == []

def test_unused_time_frames_data_checks_are_closed():
    """Forget the failures of a time frame no strategy uses any more, so they alert again if it returns"""
    watch = DataCheckWatch()
    watch.update("30Min", CHECKED, {"MSFT": "TypeError: bad"})

    watch.keep_time_frames({"15Min"})

    assert len(watch.update("30Min", CHECKED, {"MSFT": "TypeError: bad"})) == 1

def test_data_check_no_longer_made_is_closed_silently():
    """Send no recovery for a failing ticker that wasn't checked, and alert it again if it returns failing"""
    watch = DataCheckWatch()
    watch.update("15Min", CHECKED, {"MSFT": "TypeError: bad"})

    left = watch.update("15Min", {"AAPL"}, {})
    back = watch.update("15Min", CHECKED, {"MSFT": "TypeError: bad"})

    assert (left, len(back)) == ([], 1)

def test_data_checks_recover_when_the_other_failing_ticker_left():
    """Send the recovery of a ticker that works again even when another failing one left the list"""
    watch = DataCheckWatch()
    watch.update("15Min", CHECKED, {"AAPL": "TypeError: bad", "MSFT": "TypeError: bad"})

    assert watch.update("15Min", {"AAPL"}, {}) == ["15Min data checks work again."]

def test_ticker_not_checked_on_one_time_frame_stays_failing_on_another():
    """Keep MSFT's 30Min failure open when 15Min no longer checks MSFT"""
    watch = DataCheckWatch()
    watch.update("30Min", CHECKED, {"MSFT": "TypeError: bad"})

    watch.update("15Min", {"AAPL"}, {})

    assert watch.update("30Min", CHECKED, {"MSFT": "TypeError: bad"}) == []
