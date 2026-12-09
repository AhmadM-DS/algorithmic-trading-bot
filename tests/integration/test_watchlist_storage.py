from datetime import date

import pyodbc
import pytest

from storage.watchlist import get_or_create_ticker, insert_watchlist_hit

DAY_1 = date(2026, 10, 5)
DAY_2 = date(2026, 10, 6)
VERSION = "1.0.0"
RUN_0 = {"run_minute": 0, "screener_version": VERSION}

def fetch_ticker(conn, ticker):
    return conn.execute("SELECT ticker_id, first_seen, is_active FROM tickers WHERE ticker = ?",
                        (ticker,)).fetchone()

def count_hits(conn, ticker):
    return conn.execute("SELECT COUNT(*) FROM watchlist_history wh "
                        "JOIN tickers t ON t.ticker_id = wh.ticker_id WHERE t.ticker = ?",
                        (ticker,)).fetchone()[0]

def test_new_ticker_is_created(bot_conn):
    ticker_id = get_or_create_ticker(bot_conn, "NVDA", DAY_1)
    row = fetch_ticker(bot_conn, "NVDA")
    assert row.ticker_id == ticker_id
    assert row.first_seen == DAY_1
    assert row.is_active

def test_existing_ticker_keeps_id_and_first_seen(bot_conn):
    first_id = get_or_create_ticker(bot_conn, "NVDA", DAY_1)
    second_id = get_or_create_ticker(bot_conn, "NVDA", DAY_2)
    assert first_id == second_id
    assert fetch_ticker(bot_conn, "NVDA").first_seen == DAY_1

def test_hit_is_saved(bot_conn):
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "biggest-gainers", True, **RUN_0)
    row = bot_conn.execute("SELECT [date], [source], selected FROM watchlist_history").fetchone()
    assert row.date == DAY_1
    assert row.source == "biggest-gainers"
    assert row.selected

def test_duplicate_hit_returns_false(bot_conn):
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "biggest-gainers", True, **RUN_0)
    assert not insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "biggest-gainers", False, **RUN_0)
    assert count_hits(bot_conn, "NVDA") == 1

def test_same_ticker_other_source_or_day_is_saved(bot_conn):
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "biggest-gainers", True, **RUN_0)
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "most-active", True, run_minute=0, screener_version=VERSION)
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_2, "biggest-gainers", True, **RUN_0)
    assert count_hits(bot_conn, "NVDA") == 3

def test_other_integrity_errors_are_raised(bot_conn):
    with pytest.raises(pyodbc.IntegrityError):
        insert_watchlist_hit(bot_conn, "NVDA", DAY_1, None, True, run_minute=0, screener_version=VERSION)

def test_same_ticker_in_a_later_run_is_saved(bot_conn):
    """Save a ticker again when a later run of the same screen finds it (6.6 D2)"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "biggest-gainers", True, run_minute=0, screener_version=VERSION)

    saved = insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "biggest-gainers", True, run_minute=15,
                                 screener_version=VERSION)

    assert saved
    assert count_hits(bot_conn, "NVDA") == 2

def test_same_run_twice_is_a_duplicate(bot_conn):
    """Skip a repeat of the same ticker in the same run"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "biggest-gainers", True, run_minute=15, screener_version=VERSION)

    saved = insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "biggest-gainers", False, run_minute=15,
                                 screener_version=VERSION)

    assert not saved
    assert count_hits(bot_conn, "NVDA") == 1

def test_hit_saves_its_run_and_screener_version(bot_conn):
    """Save which run found the hit and the screener version that picked it"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, "biggest-gainers", True, run_minute=15, screener_version="2.1.0")

    row = bot_conn.execute("SELECT run_minute, screener_version FROM watchlist_history").fetchone()

    assert (row.run_minute, row.screener_version) == (15, "2.1.0")

def test_an_older_row_defaults_to_the_first_run(bot_conn):
    """Read a row saved before 019 as the open's run, with no screener version"""
    ticker_id = get_or_create_ticker(bot_conn, "NVDA", DAY_1)
    bot_conn.execute("INSERT INTO watchlist_history ([date], [source], selected, ticker_id) VALUES (?, 'g', 1, ?)",
                     (DAY_1, ticker_id))

    row = bot_conn.execute("SELECT run_minute, screener_version FROM watchlist_history").fetchone()

    assert (row.run_minute, row.screener_version) == (0, None)
