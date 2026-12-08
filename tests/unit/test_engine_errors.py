"""
test_engine_errors.py
Unit tests for the error watch, the data check watch and the share count watch: one alert when something starts
failing, one when it recovers
"""

#Local Imports
from engine.errors import DataCheckWatch, ErrorWatch, ShareCountWatch, held_note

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

DOWN = "BrokerUnavailable: read timed out"

def test_share_count_not_needed_says_nothing():
    """Say nothing in a cycle where no sell needed a count"""

    assert ShareCountWatch().update(None, None) == []

def test_share_count_from_alpaca_says_nothing():
    """Say nothing while Alpaca gives the counts"""

    assert ShareCountWatch().update("alpaca", None) == []

def test_selling_from_the_snapshots_count_alerts_health_once():
    """Alert health once when sells are counted from the risk snapshot, not on every cycle"""
    watch = ShareCountWatch()

    first, second = watch.update("snapshot", DOWN), watch.update("snapshot", DOWN)

    assert first == [(False, f"Alpaca didn't give share counts ({DOWN}); sells are counted from the risk "
                             "snapshot's, read earlier this cycle, until it does.")]
    assert second == []

def test_no_count_at_all_alerts_critical_once():
    """Alert critical once when there's no count at all: no sell can go out. The text doesn't say why there's no
    snapshot count, since a bug reading Alpaca's leaves the snapshot's unused too"""
    watch = ShareCountWatch()

    first, second = watch.update("none", DOWN), watch.update("none", DOWN)

    assert first == [(True, f"No share counts this cycle ({DOWN}). No sell goes out until Alpaca answers; the bot "
                            "retries every cycle.")]
    assert second == []

BACK = "Alpaca's share counts are back; sells are counted from them again."

def test_snapshot_count_recovers_on_health_once():
    """Send one health recovery when Alpaca's counts are back after sells were counted from the snapshot"""
    watch = ShareCountWatch()
    watch.update("snapshot", DOWN)

    assert (watch.update("alpaca", None), watch.update("alpaca", None)) == ([(False, BACK)], [])

def test_no_count_recovers_on_critical_once():
    """Send one critical recovery when Alpaca's counts are back after there was no count at all"""
    watch = ShareCountWatch()
    watch.update("none", DOWN)

    assert (watch.update("alpaca", None), watch.update("alpaca", None)) == ([(True, BACK)], [])

def test_snapshot_then_no_count_recovers_on_both_channels():
    """Close both alerts, health and critical, when Alpaca answers after the count went from the snapshot's to none"""
    watch = ShareCountWatch()
    watch.update("snapshot", DOWN)
    watch.update("none", DOWN)

    assert watch.update("alpaca", None) == [(False, BACK), (True, BACK)]

def test_losing_the_snapshot_too_escalates_to_critical():
    """Alert critical when sells counted from the snapshot lose that count too"""
    watch = ShareCountWatch()
    watch.update("snapshot", DOWN)

    assert watch.update("none", DOWN)[0][0] is True

def test_snapshot_coming_back_closes_the_critical_alert_and_opens_the_health_one():
    """Tell critical that sells go out again once the snapshot's count is back, and health that they're counted from
    it, since Alpaca still doesn't answer"""
    watch = ShareCountWatch()
    watch.update("none", DOWN)

    assert watch.update("snapshot", DOWN) == [
        (True, "Sells go out again, counted from the risk snapshot's share count; Alpaca still doesn't give counts."),
        (False, f"Alpaca didn't give share counts ({DOWN}); sells are counted from the risk snapshot's, read earlier "
                "this cycle, until it does.")]
    assert watch.update("alpaca", None) == [(False, BACK)]

def test_counts_unknown_this_cycle_keep_the_failure_open():
    """Keep a failure open through a cycle that needed no count, so it's neither closed nor alerted again"""
    watch = ShareCountWatch()
    watch.update("snapshot", DOWN)

    assert (watch.update(None, None), watch.update("snapshot", DOWN)) == ([], [])

HELD_NOTE = ("Held: AAPL. No sell signal for it until this works; its stop and target still work, and day positions "
             "still close at the end of the day.")

def test_strategy_failing_on_a_held_ticker_says_its_sell_signals_stop():
    """Name the held tickers among a strategy's new failures and say their sell signals stop"""
    watch = ErrorWatch()

    messages = watch.update("momentum", tickers={"AAPL", "MSFT"}, failed={"AAPL": "KeyError: 'close'"}, clean={"MSFT"},
                            held={"AAPL", "TSLA"})

    assert messages == [f"momentum failed on 1 ticker: AAPL (KeyError: 'close'). Its other tickers still run. "
                        f"{HELD_NOTE}"]

def test_data_check_failing_on_a_held_ticker_says_its_sell_signals_stop():
    """Name the held tickers among the new data check failures and say their sell signals stop"""
    watch = DataCheckWatch()

    messages = watch.update("15Min", CHECKED, {"AAPL": "ValueError: bad"}, held={"AAPL"})

    assert messages == ["15Min data checks failed on 1 ticker: AAPL (ValueError: bad). Those tickers are skipped; the "
                        f"others still run. {HELD_NOTE}"]

def test_held_note_names_several_tickers():
    """Say "them" and "their" for more than one held ticker"""

    assert held_note({"MSFT", "AAPL"}) == ("Held: AAPL, MSFT. No sell signal for them until this works; their stop "
                                           "and target still work, and day positions still close at the end of the "
                                           "day.")

def test_failure_on_tickers_not_held_has_no_note():
    """Add nothing when no held ticker is failing"""

    assert held_note(set()) == ""

def test_failing_says_whether_a_count_failure_is_open():
    """Say a count failure is open until Alpaca's counts are back, so the cycle can check them without a sell"""
    watch = ShareCountWatch()
    before = watch.failing()
    watch.update("snapshot", DOWN)
    during = watch.failing()
    watch.update("alpaca", None)

    assert (before, during, watch.failing()) == (False, True, False)
