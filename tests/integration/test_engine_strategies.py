"""
test_engine_strategies.py
Integration tests for the strategy-run step: one fetch per time frame, data_health, each strategy on its own copy
of the candles, one alert when a fetch or a ticker starts or stops failing
"""

#Third Party Libraries
import pandas as pd
import pyodbc
import pytest
import requests

#Local Imports
import engine.strategies as strategies_step
from engine.errors import DataCheckWatch, ErrorWatch, held_note
from engine.strategies import run_strategies
from engine_samples import (CALENDAR, LIVE_PROFILE, Buyer, Faulty, FakeDataClient, HalfHourBuyer, Recorder,
                            Scribbler, Seller, ShortBuyer, Wordy, alpaca_bars, ny)
from fill_samples import CommitCounter, FailingConnection
from logger import ChangeLog, api_log
from risk_samples import add_strategy
from watchlist import Watchlist

NOW = ny("2026-11-25 10:20").to_pydatetime()
"""Mid-session: the 9:30, 9:45 and 10:00 candles are closed, 10:15 is still forming"""

def run(conn, client, due, watchlist=("AAPL",), positions=None, error_watch=None, fetch_watch=None, alert=None,
        check_watch=None, urgent=None, held_only=frozenset()):
    """Run the step at NOW with fresh watches unless given; commits are counted, never made"""
    counter = conn if isinstance(conn, CommitCounter) else CommitCounter(conn)
    return run_strategies(counter, client, due, watchlist=Watchlist(tuple(watchlist)),
                          positions=positions or {}, context=None, now=NOW,
                          calendar=CALENDAR, profile=LIVE_PROFILE, error_watch=error_watch or ErrorWatch(),
                          fetch_watch=fetch_watch or ChangeLog(api_log),
                          check_watch=check_watch or DataCheckWatch(), alert=alert, urgent=urgent,
                          held_only=held_only)

class Fixed(Buyer):
    """Test-only strategy: faulty after its fix, buying everything"""
    NAME = "faulty"

def tagged(lookback_only):
    """Wrap lookback_only so each frame it returns knows its ticker (for a check that fails on some tickers)"""
    def wrapper(candles, *args, **kwargs):
        frames = lookback_only(candles, *args, **kwargs)
        for ticker, frame in frames.items():
            frame.attrs["ticker"] = ticker
        return frames
    return wrapper

class Channels:
    """Collects what run_strategies sends to each sender"""

    def __init__(self):
        self.health, self.critical = [], []

    def senders(self) -> dict:
        return {"alert": self.health.append, "urgent": self.critical.append}

    def starts(self, length: int = 30) -> tuple:
        return ([message[:length] for message in self.health], [message[:length] for message in self.critical])

def client_with(*bars) -> FakeDataClient:
    """A data client answering every request with these bars"""
    client = FakeDataClient()
    client.bars = pd.concat(bars)
    return client

def test_due_strategy_signal_becomes_a_candidate(bot_conn):
    """Turn a due strategy's signal into a Candidate with its name and id, and count it as fetched"""
    strategy_id = add_strategy(bot_conn, name="buyer")

    result = run(bot_conn, FakeDataClient("AAPL"), [(Buyer(), strategy_id)])

    [candidate] = result.candidates
    assert (candidate.strategy, candidate.strategy_id, candidate.signal.ticker, candidate.signal.side) == \
        ("buyer", strategy_id, "AAPL", "buy")
    assert set(result.fetched) == {"buyer"}

def test_strategies_on_one_time_frame_share_one_request_with_their_own_lookback(bot_conn):
    """Ask Alpaca once for two 15Min strategies, and cut each one's candles to its own lookback"""
    client, recorder = FakeDataClient("AAPL"), Recorder()

    result = run(bot_conn, client, [(Buyer(), add_strategy(bot_conn, name="buyer")),
                                    (recorder, add_strategy(bot_conn, name="recorder"))])

    assert (len(client.requests), recorder.seen["AAPL"][0], set(result.fetched)) == (1, [2.0, 3.0],
                                                                                     {"buyer", "recorder"})

def test_each_strategy_gets_its_own_copy_of_the_candles(bot_conn):
    """Keep a strategy that overwrites its candles from changing what the next strategy on the same fetch sees"""
    recorder = Recorder()

    run(bot_conn, FakeDataClient("AAPL"), [(Scribbler(), add_strategy(bot_conn, name="scribbler")),
                                           (recorder, add_strategy(bot_conn, name="recorder"))])

    assert recorder.seen["AAPL"][0] == [2.0, 3.0]

def test_strategy_runs_its_watchlist_and_held_tickers_with_its_shares(bot_conn):
    """Give a strategy the watchlist plus its own open positions (not another strategy's) and its shares held"""
    recorder, other_id = Recorder(), add_strategy(bot_conn, name="other")
    recorder_id = add_strategy(bot_conn, name="recorder")
    positions = {(recorder_id, "MSFT"): 5, (other_id, "TSLA"): 3}

    run(bot_conn, FakeDataClient("AAPL", "MSFT", "TSLA"), [(recorder, recorder_id)], positions=positions)

    assert {ticker: position for ticker, (_, position) in recorder.seen.items()} == {"AAPL": 0, "MSFT": 5}

def test_strategy_failing_on_one_ticker_still_runs_the_rest_and_alerts_once(bot_conn):
    """Keep running a strategy's other tickers when one raises, and alert that one failure once"""
    error_watch = ErrorWatch()
    due = [(Faulty(), add_strategy(bot_conn, name="faulty"))]
    client = FakeDataClient("AAPL", "MSFT", "TSLA")

    first = run(bot_conn, client, due, watchlist=("AAPL", "MSFT", "TSLA"), error_watch=error_watch)
    second = run(bot_conn, client, due, watchlist=("AAPL", "MSFT", "TSLA"), error_watch=error_watch)

    assert [candidate.signal.ticker for candidate in first.candidates] == ["AAPL", "TSLA"]
    assert (first.alerts, first.errors) == (["faulty failed on 1 ticker: MSFT (ValueError: bad MSFT). "
                                             "Its other tickers still run."], 1)
    assert (second.alerts, second.errors) == ([], 1)

def test_sell_without_a_position_is_dropped(bot_conn):
    """Keep only sells of tickers the strategy holds; a sell of nothing isn't saved (D5)"""
    seller_id = add_strategy(bot_conn, name="seller")

    result = run(bot_conn, FakeDataClient("AAPL", "MSFT"), [(Seller(), seller_id)], watchlist=("AAPL",),
                 positions={(seller_id, "MSFT"): 5})

    assert [(c.signal.ticker, c.signal.side) for c in result.candidates] == [("MSFT", "sell")]

def test_failed_fetch_skips_only_its_time_frame_and_alerts_on_change(bot_conn):
    """Skip the 15Min strategies while their fetch fails (alerting once), run 30Min ones, and alert the recovery"""
    fetch_watch = ChangeLog(api_log)
    due = [(Buyer(), add_strategy(bot_conn, name="buyer")), (HalfHourBuyer(), add_strategy(bot_conn, name="half_hour"))]
    down = FakeDataClient("AAPL", error=requests.exceptions.ConnectionError("down"), fail={"15Min"})

    first = run(bot_conn, down, due, fetch_watch=fetch_watch)
    second = run(bot_conn, down, due, fetch_watch=fetch_watch)
    back = run(bot_conn, FakeDataClient("AAPL"), due, fetch_watch=fetch_watch)

    assert (set(first.fetched), first.errors, second.alerts) == ({"half_hour"}, 1, [])
    assert first.alerts == ["Couldn't fetch 15Min candles for buyer: ConnectionError: down. Those strategies skip "
                            "until it works; exits still run."]
    assert (set(back.fetched), back.alerts) == ({"buyer", "half_hour"}, ["15Min candles are back; buyer runs again."])

def test_empty_ticker_is_saved_as_bad_data_and_not_given_to_the_strategy(bot_conn):
    """Save a bad data_health row for a ticker with no candles, skip it for the strategy, and count it"""
    recorder = Recorder()
    conn = CommitCounter(bot_conn)

    result = run(conn, FakeDataClient("AAPL"), [(recorder, add_strategy(bot_conn, name="recorder"))],
                 watchlist=("AAPL", "ZZZZ"))

    rows = bot_conn.execute("SELECT d.[status] FROM data_health d JOIN tickers t ON t.ticker_id = d.ticker_id "
                            "WHERE t.ticker = 'ZZZZ'").fetchall()
    assert (list(recorder.seen), [row.status for row in rows]) == (["AAPL"], ["bad"])
    assert (result.tickers_checked, result.tickers_bad, conn.commits) == (2, 1, 1)

def test_failed_data_health_save_is_dropped_and_strategies_still_run(bot_conn):
    """Drop the data_health rows when their save hits a data error, and still run the strategy on good tickers"""
    denied = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'data_health'")
    conn = FailingConnection(bot_conn, "INSERT INTO data_health", denied)
    recorder = Recorder()

    result = run(conn, FakeDataClient("AAPL"), [(recorder, add_strategy(bot_conn, name="recorder"))],
                 watchlist=("AAPL", "ZZZZ"))

    assert (list(recorder.seen), set(result.fetched), conn.commits, conn.rollbacks) == (["AAPL"], {"recorder"}, 0, 1)

def test_lost_connection_on_data_health_save_ends_the_step(bot_conn):
    """Raise a lost connection from the data_health save, after asking for a rollback, so the cycle ends"""
    conn = FailingConnection(bot_conn, "INSERT INTO data_health",
                             pyodbc.OperationalError("08S01", "Communication link failure"))

    with pytest.raises(pyodbc.OperationalError, match="Communication link failure"):
        run(conn, FakeDataClient("AAPL"), [(Recorder(), add_strategy(bot_conn, name="recorder"))],
            watchlist=("AAPL", "ZZZZ"))

    assert (conn.commits, conn.rollbacks) == (0, 1)

def test_ticker_whose_data_check_fails_is_skipped_and_the_rest_still_run(bot_conn, monkeypatch):
    """Skip one ticker whose data check raises (counted bad and as an error); the other tickers still run"""
    import engine.strategies
    real, calls = engine.strategies.check_candles, []

    def fails_on_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise TypeError("bad timestamp")
        return real(*args, **kwargs)

    monkeypatch.setattr("engine.strategies.check_candles", fails_on_second)
    recorder = Recorder()

    result = run(bot_conn, FakeDataClient("AAPL", "MSFT"), [(recorder, add_strategy(bot_conn, name="recorder"))],
                 watchlist=("AAPL", "MSFT"))

    assert (list(recorder.seen), result.tickers_checked, result.tickers_bad, result.errors) == (["AAPL"], 2, 1, 1)

def test_bug_in_one_time_frame_alerts_once_and_the_others_still_run(bot_conn, monkeypatch):
    """Skip a time frame whose run hits a bug (alerted once), and still run the other time frames"""
    import engine.strategies
    real = engine.strategies.get_candles

    def broken_for_15(data_client, tickers, time_frame, *args, **kwargs):
        if time_frame == "15Min":
            raise RuntimeError("boom")
        return real(data_client, tickers, time_frame, *args, **kwargs)

    monkeypatch.setattr("engine.strategies.get_candles", broken_for_15)
    fetch_watch = ChangeLog(api_log)
    due = [(Buyer(), add_strategy(bot_conn, name="buyer")), (HalfHourBuyer(), add_strategy(bot_conn, name="half_hour"))]

    first = run(bot_conn, FakeDataClient("AAPL"), due, fetch_watch=fetch_watch)
    second = run(bot_conn, FakeDataClient("AAPL"), due, fetch_watch=fetch_watch)

    assert (set(first.fetched), first.errors, second.alerts) == ({"half_hour"}, 1, [])
    assert first.alerts == ["Couldn't run the 15Min strategies (buyer): RuntimeError: boom. The other time frames "
                            "still run."]

def test_data_check_bug_alerts_once_per_time_frame_and_once_on_recovery(bot_conn, monkeypatch):
    """Alert once while a ticker's data check keeps raising, and once when the checks work again"""
    import engine.strategies
    real = engine.strategies.check_candles

    def fails_on_msft(frame, *args, **kwargs):
        if not frame.empty and "MSFT" in failing:
            raise TypeError("bad timestamp")
        return real(frame, *args, **kwargs)

    failing = {"MSFT"}
    monkeypatch.setattr("engine.strategies.check_candles", fails_on_msft)
    check_watch, due = DataCheckWatch(), [(Recorder(), add_strategy(bot_conn, name="recorder"))]
    client = FakeDataClient("MSFT")

    first = run(bot_conn, client, due, watchlist=("MSFT",), check_watch=check_watch)
    second = run(bot_conn, client, due, watchlist=("MSFT",), check_watch=check_watch)
    failing.clear()
    back = run(bot_conn, client, due, watchlist=("MSFT",), check_watch=check_watch)

    assert first.alerts == ["15Min data checks failed on 1 ticker: MSFT (TypeError: bad timestamp). Those tickers "
                            "are skipped; the others still run."]
    assert (second.alerts, back.alerts) == ([], ["15Min data checks work again."])

def test_failed_data_health_save_is_counted_and_alerted_once(bot_conn):
    """Count a failed data_health save as an error and alert it once while it keeps failing"""
    denied = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'data_health'")
    conn = FailingConnection(bot_conn, "INSERT INTO data_health", denied)
    fetch_watch, due = ChangeLog(api_log), [(Recorder(), add_strategy(bot_conn, name="recorder"))]

    first = run(conn, FakeDataClient("AAPL"), due, watchlist=("AAPL", "ZZZZ"), fetch_watch=fetch_watch)
    second = run(conn, FakeDataClient("AAPL"), due, watchlist=("AAPL", "ZZZZ"), fetch_watch=fetch_watch)

    alerts = [message[:40] for message in first.alerts]
    assert (first.errors, alerts) == (1, ["Couldn't save 15Min data_health rows: Pr"])
    assert second.alerts == []

def test_ticker_whose_data_check_starts_failing_while_another_still_fails_is_alerted(bot_conn, monkeypatch):
    """Alert a second ticker whose data check breaks while the first is still broken, naming only the new one"""
    import engine.strategies
    real, calls = engine.strategies.check_candles, []

    def fails_on(frame, *args, **kwargs):
        calls.append(1)
        if (len(calls) - 1) % 2 in failing:
            raise TypeError("bad timestamp")
        return real(frame, *args, **kwargs)

    monkeypatch.setattr("engine.strategies.check_candles", fails_on)
    check_watch, due = DataCheckWatch(), [(Recorder(), add_strategy(bot_conn, name="recorder"))]
    client = FakeDataClient("AAPL", "MSFT")
    failing = {0}
    first = run(bot_conn, client, due, watchlist=("AAPL", "MSFT"), check_watch=check_watch)
    failing.add(1)

    second = run(bot_conn, client, due, watchlist=("AAPL", "MSFT"), check_watch=check_watch)

    assert [message[:44] for message in first.alerts + second.alerts] == \
        ["15Min data checks failed on 1 ticker: AAPL (", "15Min data checks failed on 1 ticker: MSFT ("]

def test_time_frame_whose_fetch_fails_after_a_bug_does_not_say_it_runs_again(bot_conn, monkeypatch):
    """Say the strategies run again only once they really ran, not when the run ended at a failed fetch"""
    import engine.strategies
    real, phase = engine.strategies.get_candles, {}

    def scripted(*args, **kwargs):
        if phase["now"] == "bug":
            raise RuntimeError("boom")
        if phase["now"] == "down":
            raise requests.exceptions.ConnectionError("down")
        return real(*args, **kwargs)

    monkeypatch.setattr("engine.strategies.get_candles", scripted)
    fetch_watch, due = ChangeLog(api_log), [(Buyer(), add_strategy(bot_conn, name="buyer"))]
    alerts = []
    for tick in ("bug", "down", "fine"):
        phase["now"] = tick
        alerts.append([message[:28] for message in run(bot_conn, FakeDataClient("AAPL"), due,
                                                         fetch_watch=fetch_watch).alerts])

    assert alerts == [["Couldn't run the 15Min strat"], ["Couldn't fetch 15Min candles"],
                      ["15Min candles are back; buye", "The 15Min strategies run aga"]]

def test_bug_saving_data_health_drops_the_rows_and_the_strategies_still_run(bot_conn, monkeypatch):
    """Treat a bug saving data_health like a failed save: dropped, counted, alerted once; the strategies still run"""
    def broken_insert(*args, **kwargs):
        raise ValueError("cannot convert NaN")

    monkeypatch.setattr("engine.strategies.insert_data_health", broken_insert)
    recorder, fetch_watch = Recorder(), ChangeLog(api_log)
    conn = CommitCounter(bot_conn)

    result = run(conn, FakeDataClient("AAPL"), [(recorder, add_strategy(bot_conn, name="recorder"))],
                 watchlist=("AAPL", "ZZZZ"), fetch_watch=fetch_watch)

    assert (list(recorder.seen), result.errors, conn.commits) == (["AAPL"], 1, 0)
    assert [message[:52] for message in result.alerts] == ["Couldn't save 15Min data_health rows: ValueError: ca"]

def test_alert_is_sent_when_it_happens_so_a_lost_connection_later_cannot_lose_it(bot_conn):
    """Send each alert as it's raised: a time frame's fetch failure still reaches the owner when a later time frame
    loses the connection and the step ends"""
    lost = pyodbc.OperationalError("08S01", "Communication link failure")
    conn, sent = FailingConnection(bot_conn, "INSERT INTO data_health", lost), []
    due = [(Buyer(), add_strategy(bot_conn, name="buyer")), (HalfHourBuyer(), add_strategy(bot_conn, name="half_hour"))]
    down = FakeDataClient("AAPL", error=requests.exceptions.ConnectionError("down"), fail={"15Min"})

    with pytest.raises(pyodbc.OperationalError):
        run(conn, down, due, watchlist=("AAPL", "ZZZZ"), alert=sent.append)

    assert [message.startswith("Couldn't fetch 15Min candles") for message in sent] == [True]

def test_bug_inside_the_candle_fetch_is_logged_with_its_traceback(bot_conn, caplog):
    """Log the traceback of a fetch that failed on an answer it couldn't read, so a bug there can be found"""
    client = FakeDataClient("AAPL", error=KeyError("timestamp"), fail={"15Min"})

    run(bot_conn, client, [(Buyer(), add_strategy(bot_conn, name="buyer"))])

    assert any(record.exc_info for record in caplog.records if "fetch 15Min" in record.getMessage())

def test_data_check_reads_only_the_strategies_candles(bot_conn, use_features, monkeypatch):
    """Grade the candles the strategies use, so a longer fetch for features doesn't change data_health"""
    use_features({"closes": lambda inputs: len(inputs.candles)}, candles=3)
    checked = []
    real = strategies_step.check_candles
    monkeypatch.setattr(strategies_step, "check_candles",
                        lambda frame, *rest: checked.append(len(frame)) or real(frame, *rest))

    run(bot_conn, FakeDataClient("AAPL"), [(ShortBuyer(), add_strategy(bot_conn, name="short_buyer"))])

    assert checked == [1]

def test_halted_ticker_is_not_run_on_the_features_older_candles(bot_conn, use_features):
    """Skip a ticker whose only candles are older than the strategies reach, however far back the features go"""
    use_features({"count": lambda inputs: len(inputs.candles)}, candles=27)
    recorder = Recorder()
    client = client_with(alpaca_bars("AAPL"), alpaca_bars("MSFT", day="2026-11-23"))

    result = run(bot_conn, client, [(recorder, add_strategy(bot_conn, name="recorder"))], watchlist=("AAPL", "MSFT"))

    assert (list(recorder.seen), result.tickers_bad) == (["AAPL"], 1)

def test_thin_ticker_is_not_filled_with_the_features_older_candles(bot_conn, use_features):
    """Give a strategy only the candles its own lookback reaches, and the features the older ones too"""
    use_features({"count": lambda inputs: len(inputs.candles)}, candles=27)
    recorder = Recorder()
    client = client_with(alpaca_bars("AAPL", ("15:30", "15:45"), day="2026-11-23"), alpaca_bars("AAPL", ("10:00",)))

    result = run(bot_conn, client, [(recorder, add_strategy(bot_conn, name="recorder")),
                                    (Buyer(), add_strategy(bot_conn, name="buyer"))])

    assert (recorder.seen["AAPL"][0], [c.features.values["count"] for c in result.candidates]) == ([1.0], [3.0])

def test_result_that_is_not_a_signal_fails_only_its_ticker(bot_conn):
    """Count a strategy's bad result as its failure on that ticker, and still run its others and other strategies"""
    wordy_id, seller_id = add_strategy(bot_conn, name="wordy"), add_strategy(bot_conn, name="seller")

    result = run(bot_conn, FakeDataClient("AAPL", "MSFT", "TSLA"), [(Wordy(), wordy_id), (Seller(), seller_id)],
                 watchlist=("AAPL", "MSFT", "TSLA"), positions={(seller_id, "MSFT"): 5})

    assert [(c.strategy, c.signal.ticker) for c in result.candidates] == [("wordy", "AAPL"), ("wordy", "TSLA"),
                                                                          ("seller", "MSFT")]
    assert (result.alerts, result.errors) == (
        ["wordy failed on 1 ticker: MSFT (TypeError: generate_signal returned a str. Expected a Signal or None). Its "
         "other tickers still run."], 1)

def test_data_check_of_a_ticker_that_left_the_list_is_not_called_working(bot_conn, monkeypatch):
    """Send no recovery for a failing ticker that's no longer checked"""
    check_watch, due = DataCheckWatch(), [(Recorder(), add_strategy(bot_conn, name="recorder"))]
    with monkeypatch.context() as patch:
        patch.setattr(strategies_step, "check_candles", lambda *args: 1 / 0)
        run(bot_conn, FakeDataClient("MSFT"), due, watchlist=("MSFT",), check_watch=check_watch)

    left = run(bot_conn, FakeDataClient("AAPL"), due, watchlist=("AAPL",), check_watch=check_watch)

    assert (left.alerts, check_watch.failing) == ([], set())

def test_strategy_failing_on_a_ticker_it_doesnt_hold_alerts_health(bot_conn):
    """Send a strategy's failure on a ticker it doesn't hold to health: it only drops buys (6.5b D3)"""
    channels = Channels()
    due = [(Faulty(), add_strategy(bot_conn, name="faulty"))]

    run(bot_conn, FakeDataClient("AAPL", "MSFT"), due, watchlist=("AAPL", "MSFT"), **channels.senders())

    assert channels.starts() == (["faulty failed on 1 ticker: MSF"], [])

def test_strategy_failing_on_a_ticker_it_holds_alerts_critical_until_it_recovers(bot_conn):
    """Send a strategy's failure on a ticker it holds to critical, since its sell signal stops, and the recovery
    there too"""
    channels, error_watch = Channels(), ErrorWatch()
    faulty_id = add_strategy(bot_conn, name="faulty")
    held = {(faulty_id, "MSFT"): 5}

    run(bot_conn, FakeDataClient("AAPL", "MSFT"), [(Faulty(), faulty_id)], watchlist=("AAPL",), positions=held,
        error_watch=error_watch, **channels.senders())
    run(bot_conn, FakeDataClient("AAPL", "MSFT"), [(Fixed(), faulty_id)], watchlist=("AAPL",), positions=held,
        error_watch=error_watch, **channels.senders())

    assert channels.starts() == ([], ["faulty failed on 1 ticker: MSF", "faulty recovered on 1 ticker: "])

def test_another_strategys_position_doesnt_make_a_failure_critical(bot_conn):
    """Keep a failure on health when only another strategy holds the ticker (that one still makes its sells)"""
    channels = Channels()
    other_id = add_strategy(bot_conn, name="other")

    run(bot_conn, FakeDataClient("AAPL", "MSFT"), [(Faulty(), add_strategy(bot_conn, name="faulty"))],
        watchlist=("AAPL", "MSFT"), positions={(other_id, "MSFT"): 5}, **channels.senders())

    assert channels.starts() == (["faulty failed on 1 ticker: MSF"], [])

def test_failed_fetch_of_a_time_frame_holding_a_position_alerts_critical_until_it_recovers(bot_conn):
    """Send a fetch failure to critical when a strategy of that time frame holds a position (its sell signals
    stop), and its recovery there too; the other time frame's strategies are unaffected"""
    channels, fetch_watch = Channels(), ChangeLog(api_log)
    buyer_id = add_strategy(bot_conn, name="buyer")
    due = [(Buyer(), buyer_id), (HalfHourBuyer(), add_strategy(bot_conn, name="half_hour"))]
    down = FakeDataClient("AAPL", error=requests.exceptions.ConnectionError("down"), fail={"15Min"})

    run(bot_conn, down, due, positions={(buyer_id, "AAPL"): 5}, fetch_watch=fetch_watch, **channels.senders())
    run(bot_conn, FakeDataClient("AAPL"), due, positions={(buyer_id, "AAPL"): 5}, fetch_watch=fetch_watch,
        **channels.senders())

    assert channels.starts() == ([], ["Couldn't fetch 15Min candles f", "15Min candles are back; buyer "])

def test_failed_fetch_of_a_time_frame_holding_nothing_alerts_health(bot_conn):
    """Keep a fetch failure on health when no strategy of that time frame holds a position"""
    channels = Channels()
    half_hour_id = add_strategy(bot_conn, name="half_hour")
    due = [(Buyer(), add_strategy(bot_conn, name="buyer")), (HalfHourBuyer(), half_hour_id)]
    down = FakeDataClient("AAPL", error=requests.exceptions.ConnectionError("down"), fail={"15Min"})

    run(bot_conn, down, due, positions={(half_hour_id, "AAPL"): 5}, **channels.senders())

    assert channels.starts() == (["Couldn't fetch 15Min candles f"], [])

def test_bug_in_a_time_frame_holding_a_position_alerts_critical(bot_conn, monkeypatch):
    """Send a time frame's bug to critical when one of its strategies holds a position"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.strategies.get_candles", broken)
    channels, buyer_id = Channels(), add_strategy(bot_conn, name="buyer")

    run(bot_conn, FakeDataClient("AAPL"), [(Buyer(), buyer_id)], positions={(buyer_id, "AAPL"): 5},
        **channels.senders())

    assert channels.starts() == ([], ["Couldn't run the 15Min strateg"])

def test_data_check_failing_on_a_held_ticker_alerts_critical_until_it_works(bot_conn, monkeypatch):
    """Send a data check failure to critical when a strategy of that time frame holds the ticker (it gets no
    signal), and the recovery there too"""
    import engine.strategies
    real = engine.strategies.check_candles

    def fails_on_msft(frame, *args, **kwargs):
        if not frame.empty and failing:
            raise TypeError("bad timestamp")
        return real(frame, *args, **kwargs)

    failing = [True]
    monkeypatch.setattr("engine.strategies.check_candles", fails_on_msft)
    channels, check_watch = Channels(), DataCheckWatch()
    recorder_id = add_strategy(bot_conn, name="recorder")
    held = {(recorder_id, "MSFT"): 5}

    run(bot_conn, FakeDataClient("MSFT"), [(Recorder(), recorder_id)], watchlist=(), positions=held,
        check_watch=check_watch, **channels.senders())
    failing.clear()
    run(bot_conn, FakeDataClient("MSFT"), [(Recorder(), recorder_id)], watchlist=(), positions=held,
        check_watch=check_watch, **channels.senders())

    assert channels.starts() == ([], ["15Min data checks failed on 1 ", "15Min data checks work again."])

def test_data_check_failing_on_a_ticker_nobody_holds_alerts_health(bot_conn, monkeypatch):
    """Keep a data check failure on health when no strategy of that time frame holds the ticker"""
    monkeypatch.setattr("engine.strategies.check_candles", lambda *args, **kwargs: 1 / 0)
    channels = Channels()

    run(bot_conn, FakeDataClient("MSFT"), [(Recorder(), add_strategy(bot_conn, name="recorder"))],
        watchlist=("MSFT",), **channels.senders())

    assert channels.starts() == (["15Min data checks failed on 1 "], [])

def test_fetch_failing_before_a_position_opens_escalates_to_critical_once(bot_conn):
    """Escalate a fetch failure alerted on health to critical once when a strategy of that time frame opens a
    position while it still fails (its sell signals stop), and send the recovery there too"""
    channels, fetch_watch = Channels(), ChangeLog(api_log)
    buyer_id = add_strategy(bot_conn, name="buyer")
    down = FakeDataClient("AAPL", error=requests.exceptions.ConnectionError("down"), fail={"15Min"})
    held = {(buyer_id, "AAPL"): 5}

    run(bot_conn, down, [(Buyer(), buyer_id)], fetch_watch=fetch_watch, **channels.senders())
    run(bot_conn, down, [(Buyer(), buyer_id)], positions=held, fetch_watch=fetch_watch, **channels.senders())
    run(bot_conn, down, [(Buyer(), buyer_id)], positions=held, fetch_watch=fetch_watch, **channels.senders())
    run(bot_conn, FakeDataClient("AAPL"), [(Buyer(), buyer_id)], positions=held, fetch_watch=fetch_watch,
        **channels.senders())

    assert channels.starts(40) == (["Couldn't fetch 15Min candles for buyer: "],
                                   ["Still failing, and a position is now hel",
                                    "15Min candles are back; buyer runs again"])

def test_fetch_recovery_goes_where_its_failure_went(bot_conn):
    """Send a fetch recovery to critical when its failure went there, even if the position closed meanwhile"""
    channels, fetch_watch = Channels(), ChangeLog(api_log)
    buyer_id = add_strategy(bot_conn, name="buyer")
    down = FakeDataClient("AAPL", error=requests.exceptions.ConnectionError("down"), fail={"15Min"})

    run(bot_conn, down, [(Buyer(), buyer_id)], positions={(buyer_id, "AAPL"): 5}, fetch_watch=fetch_watch,
        **channels.senders())
    run(bot_conn, FakeDataClient("AAPL"), [(Buyer(), buyer_id)], fetch_watch=fetch_watch, **channels.senders())

    assert channels.starts() == ([], ["Couldn't fetch 15Min candles f", "15Min candles are back; buyer "])

def test_new_fetch_failure_after_a_critical_one_starts_on_health(bot_conn):
    """Start a new failure on health when nothing is held, even though the last one went to critical"""
    channels, fetch_watch = Channels(), ChangeLog(api_log)
    buyer_id = add_strategy(bot_conn, name="buyer")
    down = FakeDataClient("AAPL", error=requests.exceptions.ConnectionError("down"), fail={"15Min"})

    run(bot_conn, down, [(Buyer(), buyer_id)], positions={(buyer_id, "AAPL"): 5}, fetch_watch=fetch_watch,
        **channels.senders())
    run(bot_conn, FakeDataClient("AAPL"), [(Buyer(), buyer_id)], fetch_watch=fetch_watch, **channels.senders())
    run(bot_conn, down, [(Buyer(), buyer_id)], fetch_watch=fetch_watch, **channels.senders())

    assert channels.starts() == (["Couldn't fetch 15Min candles f"],
                                 ["Couldn't fetch 15Min candles f", "15Min candles are back; buyer "])

def test_bug_failing_before_a_position_opens_escalates_to_critical(bot_conn, monkeypatch):
    """Escalate a time frame's bug alerted on health to critical once one of its strategies holds a position"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.strategies.get_candles", broken)
    channels, fetch_watch, buyer_id = Channels(), ChangeLog(api_log), add_strategy(bot_conn, name="buyer")

    run(bot_conn, FakeDataClient("AAPL"), [(Buyer(), buyer_id)], fetch_watch=fetch_watch, **channels.senders())
    run(bot_conn, FakeDataClient("AAPL"), [(Buyer(), buyer_id)], positions={(buyer_id, "AAPL"): 5},
        fetch_watch=fetch_watch, **channels.senders())

    assert channels.starts() == (["Couldn't run the 15Min strateg"], ["Still failing, and a position "])

def test_strategy_failing_before_it_holds_the_ticker_escalates_to_critical_once(bot_conn):
    """Escalate a strategy's failure alerted on health to critical once it holds the ticker (its sell signal
    stops), and send the recovery there too"""
    channels, error_watch = Channels(), ErrorWatch()
    faulty_id = add_strategy(bot_conn, name="faulty")
    held = {(faulty_id, "MSFT"): 5}

    run(bot_conn, FakeDataClient("MSFT"), [(Faulty(), faulty_id)], watchlist=("MSFT",), error_watch=error_watch,
        **channels.senders())
    for _ in range(2):
        run(bot_conn, FakeDataClient("MSFT"), [(Faulty(), faulty_id)], watchlist=("MSFT",), positions=held,
            error_watch=error_watch, **channels.senders())
    run(bot_conn, FakeDataClient("MSFT"), [(Fixed(), faulty_id)], watchlist=("MSFT",), positions=held,
        error_watch=error_watch, **channels.senders())

    assert channels.starts(40) == (["faulty failed on 1 ticker: MSFT (ValueEr"],
                                   ["faulty still fails on MSFT, which it now", "faulty recovered on 1 ticker: MSFT."])

def test_strategy_recovery_goes_where_its_failure_went(bot_conn):
    """Send a strategy's recovery to critical when its failure went there, even if the position closed meanwhile"""
    channels, error_watch = Channels(), ErrorWatch()
    faulty_id = add_strategy(bot_conn, name="faulty")

    run(bot_conn, FakeDataClient("MSFT"), [(Faulty(), faulty_id)], watchlist=("MSFT",),
        positions={(faulty_id, "MSFT"): 5}, error_watch=error_watch, **channels.senders())
    run(bot_conn, FakeDataClient("MSFT"), [(Fixed(), faulty_id)], watchlist=("MSFT",), error_watch=error_watch,
        **channels.senders())

    assert channels.starts() == ([], ["faulty failed on 1 ticker: MSF", "faulty recovered on 1 ticker: "])

def test_data_check_failing_before_the_ticker_is_held_escalates_to_critical(bot_conn, monkeypatch):
    """Escalate a data check failure alerted on health to critical once a strategy of that time frame holds the
    ticker, and send the recovery there too"""
    import engine.strategies
    real = engine.strategies.check_candles

    def fails(frame, *args, **kwargs):
        if not frame.empty and failing:
            raise TypeError("bad timestamp")
        return real(frame, *args, **kwargs)

    failing = [True]
    monkeypatch.setattr("engine.strategies.check_candles", fails)
    channels, check_watch = Channels(), DataCheckWatch()
    recorder_id = add_strategy(bot_conn, name="recorder")
    held = {(recorder_id, "MSFT"): 5}

    run(bot_conn, FakeDataClient("MSFT"), [(Recorder(), recorder_id)], watchlist=("MSFT",),
        check_watch=check_watch, **channels.senders())
    run(bot_conn, FakeDataClient("MSFT"), [(Recorder(), recorder_id)], watchlist=("MSFT",), positions=held,
        check_watch=check_watch, **channels.senders())
    failing.clear()
    run(bot_conn, FakeDataClient("MSFT"), [(Recorder(), recorder_id)], watchlist=("MSFT",), check_watch=check_watch,
        **channels.senders())

    assert channels.starts(40) == (["15Min data checks failed on 1 ticker: MS"],
                                   ["15Min data checks still fail on MSFT, wh", "15Min data checks work again."])

def note_for(*tickers) -> str:
    """The sentence a failure on held tickers ends with (6.5c D10)"""
    return held_note(set(tickers))

def test_strategy_failing_on_a_held_ticker_says_its_sell_signals_stop(bot_conn):
    """End a strategy's failure on a ticker it holds with the held note"""
    channels, faulty_id = Channels(), add_strategy(bot_conn, name="faulty")

    run(bot_conn, FakeDataClient("AAPL", "MSFT"), [(Faulty(), faulty_id)], watchlist=("AAPL",),
        positions={(faulty_id, "MSFT"): 5}, **channels.senders())

    assert [message.endswith(note_for("MSFT")) for message in channels.critical] == [True]

def test_failed_fetch_of_a_time_frame_holding_a_position_names_the_held_tickers(bot_conn):
    """End a fetch failure of a time frame whose strategies hold positions with the held note"""
    channels, buyer_id = Channels(), add_strategy(bot_conn, name="buyer")
    down = FakeDataClient("AAPL", error=requests.exceptions.ConnectionError("down"), fail={"15Min"})

    run(bot_conn, down, [(Buyer(), buyer_id)], positions={(buyer_id, "AAPL"): 5}, **channels.senders())

    assert [message.endswith(note_for("AAPL")) for message in channels.critical] == [True]

def test_bug_in_a_time_frame_holding_a_position_names_the_held_tickers(bot_conn, monkeypatch):
    """End a time frame's bug with the held note when its strategies hold positions"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.strategies.get_candles", broken)
    channels, buyer_id = Channels(), add_strategy(bot_conn, name="buyer")

    run(bot_conn, FakeDataClient("AAPL"), [(Buyer(), buyer_id)], positions={(buyer_id, "AAPL"): 5},
        **channels.senders())

    assert [message.endswith(note_for("AAPL")) for message in channels.critical] == [True]

def test_data_check_failing_on_a_held_ticker_names_it(bot_conn, monkeypatch):
    """End a data check failure on a held ticker with the held note"""
    monkeypatch.setattr(strategies_step, "check_candles", lambda *args: 1 / 0)
    channels, recorder_id = Channels(), add_strategy(bot_conn, name="recorder")

    run(bot_conn, FakeDataClient("MSFT"), [(Recorder(), recorder_id)], watchlist=("MSFT",),
        positions={(recorder_id, "MSFT"): 5}, **channels.senders())

    assert [message.endswith(note_for("MSFT")) for message in channels.critical] == [True]

def test_data_check_that_partly_clears_then_breaks_again_alerts_again(bot_conn, monkeypatch):
    """Alert a ticker again when its data check breaks after working while another ticker kept failing"""
    broken = {"AAPL", "MSFT"}

    def check(frame, *args):
        if frame.attrs.get("ticker") in broken:
            raise ValueError("bad")
        return real_check(frame, *args)

    real_check = strategies_step.check_candles
    monkeypatch.setattr(strategies_step, "check_candles", check)
    monkeypatch.setattr(strategies_step, "lookback_only", tagged(strategies_step.lookback_only))
    check_watch, recorder_id = DataCheckWatch(), add_strategy(bot_conn, name="recorder")
    due = [(Recorder(), recorder_id)]
    runs = []
    for failing in ({"AAPL", "MSFT"}, {"MSFT"}, {"AAPL", "MSFT"}):
        broken.clear()
        broken.update(failing)
        runs.append(run(bot_conn, FakeDataClient("AAPL", "MSFT"), due, watchlist=("AAPL", "MSFT"),
                        check_watch=check_watch).alerts)

    assert runs == [["15Min data checks failed on 2 tickers: AAPL (ValueError: bad), MSFT (ValueError: bad). Those "
                     "tickers are skipped; the others still run."], [],
                    ["15Min data checks failed on 1 ticker: AAPL (ValueError: bad). Those tickers are skipped; the "
                     "others still run."]]

def test_off_strategy_runs_on_its_held_tickers_while_a_live_one_runs_on_the_watchlist(bot_conn):
    """Give an off strategy only the tickers it holds and a live one of the same time frame the watchlist, in one run"""
    buyer_id, seller_id = add_strategy(bot_conn, name="buyer"), add_strategy(bot_conn, name="seller")

    result = run(bot_conn, FakeDataClient("AAPL", "MSFT"), [(Buyer(), buyer_id), (Seller(), seller_id)],
                 watchlist=("AAPL",), positions={(seller_id, "MSFT"): 5}, held_only=frozenset({seller_id}))

    assert sorted((c.strategy, c.signal.ticker) for c in result.candidates) == [("buyer", "AAPL"), ("seller", "MSFT")]
