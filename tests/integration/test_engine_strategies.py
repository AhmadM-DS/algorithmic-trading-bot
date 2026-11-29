"""
test_engine_strategies.py
Integration tests for the strategy-run step: one fetch per time frame, data_health, each strategy on its own copy
of the candles, and one alert when a fetch or a ticker starts or stops failing
"""

#Third Party Libraries
import pyodbc
import pytest
import requests

#Local Imports
from engine.errors import ErrorWatch
from engine.strategies import run_strategies
from engine_samples import (CALENDAR, LIVE_PROFILE, Buyer, Faulty, FakeDataClient, HalfHourBuyer, Recorder,
                            Scribbler, Seller, ny)
from fill_samples import CommitCounter, FailingConnection
from logger import ChangeLog, api_log
from risk_samples import add_strategy

NOW = ny("2026-11-25 10:20").to_pydatetime()
"""Mid-session: the 9:30, 9:45 and 10:00 candles are closed, 10:15 is still forming"""

def run(conn, client, due, watchlist=("AAPL",), positions=None, error_watch=None, fetch_watch=None, alert=None):
    """Run the step at NOW with fresh watches unless given; commits are counted, never made"""
    counter = conn if isinstance(conn, CommitCounter) else CommitCounter(conn)
    return run_strategies(counter, client, due, watchlist=list(watchlist), positions=positions or {}, now=NOW,
                          calendar=CALENDAR, profile=LIVE_PROFILE, error_watch=error_watch or ErrorWatch(),
                          fetch_watch=fetch_watch or ChangeLog(api_log), alert=alert)

def test_due_strategy_signal_becomes_a_candidate(bot_conn):
    """Turn a due strategy's signal into a Candidate with its name and id, and count it as fetched"""
    strategy_id = add_strategy(bot_conn, name="buyer")

    result = run(bot_conn, FakeDataClient("AAPL"), [(Buyer(), strategy_id)])

    [candidate] = result.candidates
    assert (candidate.strategy, candidate.strategy_id, candidate.signal.ticker, candidate.signal.side) == \
        ("buyer", strategy_id, "AAPL", "buy")
    assert result.fetched == {"buyer"}

def test_strategies_on_one_time_frame_share_one_request_with_their_own_lookback(bot_conn):
    """Ask Alpaca once for two 15Min strategies, and cut each one's candles to its own lookback"""
    client, recorder = FakeDataClient("AAPL"), Recorder()

    result = run(bot_conn, client, [(Buyer(), add_strategy(bot_conn, name="buyer")),
                                    (recorder, add_strategy(bot_conn, name="recorder"))])

    assert (len(client.requests), recorder.seen["AAPL"][0], result.fetched) == (1, [2.0, 3.0], {"buyer", "recorder"})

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

    assert (first.fetched, first.errors, second.alerts) == ({"half_hour"}, 1, [])
    assert first.alerts == ["Couldn't fetch 15Min candles for buyer: ConnectionError: down. Those strategies skip "
                            "until it works; exits still run."]
    assert (back.fetched, back.alerts) == ({"buyer", "half_hour"}, ["15Min candles are back; buyer runs again."])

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

    assert (list(recorder.seen), result.fetched, conn.commits, conn.rollbacks) == (["AAPL"], {"recorder"}, 0, 1)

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

    assert (first.fetched, first.errors, second.alerts) == ({"half_hour"}, 1, [])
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
    fetch_watch, due = ChangeLog(api_log), [(Recorder(), add_strategy(bot_conn, name="recorder"))]
    client = FakeDataClient("MSFT")

    first = run(bot_conn, client, due, watchlist=("MSFT",), fetch_watch=fetch_watch)
    second = run(bot_conn, client, due, watchlist=("MSFT",), fetch_watch=fetch_watch)
    failing.clear()
    back = run(bot_conn, client, due, watchlist=("MSFT",), fetch_watch=fetch_watch)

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
    fetch_watch, due = ChangeLog(api_log), [(Recorder(), add_strategy(bot_conn, name="recorder"))]
    client = FakeDataClient("AAPL", "MSFT")
    failing = {0}
    first = run(bot_conn, client, due, watchlist=("AAPL", "MSFT"), fetch_watch=fetch_watch)
    failing.add(1)

    second = run(bot_conn, client, due, watchlist=("AAPL", "MSFT"), fetch_watch=fetch_watch)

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
