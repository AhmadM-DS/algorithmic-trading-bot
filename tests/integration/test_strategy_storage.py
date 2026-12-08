"""
test_strategy_storage.py
Integration tests for storage/strategies.py and storage/events.py against noctis_test
"""

#Standard Library
from datetime import date, datetime

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from logger import mask
from risk_samples import closed_position
from storage.events import insert_bot_event
from storage.strategies import count_open_positions, get_active_strategies, get_strategy_rows, register_strategy
from storage.watchlist import get_or_create_ticker

def as_admin(conn, sql, params=()):
    """Run one statement as the admin (the bot has no UPDATE on strategies), then switch back"""
    conn.execute("REVERT;")
    conn.execute(sql, params)
    conn.execute("EXECUTE AS USER = 'test_bot';")

def open_position(conn, strategy_id):
    """Insert one open day position for a strategy"""
    ticker_id = get_or_create_ticker(conn, "AAPL", date(2026, 10, 19))
    conn.execute("INSERT INTO positions (time_frame, holding_type, opened_at, [status], entry_quantity, "
                 "avg_entry_price, strategy_id, ticker_id) VALUES ('15Min', 'day', ?, 'open', 10, 100, ?, ?)",
                 (datetime(2026, 10, 19, 14, 0), strategy_id, ticker_id))

def test_new_strategy_is_shadow_with_no_budget(bot_conn):
    """Register a new strategy in shadow mode and unfunded"""
    inserted = register_strategy(bot_conn, "rsi_reversal", "15Min", "day")

    row = get_strategy_rows(bot_conn)["rsi_reversal"]

    assert inserted is True
    assert row["mode"] == "shadow"
    assert row["budget"] == 0
    assert row["time_frame"] == "15Min" and row["default_holding_type"] == "day"

def test_registering_twice_keeps_one_row(bot_conn):
    """Return False and keep the first row when a name is registered again"""
    register_strategy(bot_conn, "rsi_reversal", "15Min", "day")

    inserted = register_strategy(bot_conn, "rsi_reversal", "30Min", "day")

    assert inserted is False
    assert get_strategy_rows(bot_conn)["rsi_reversal"]["time_frame"] == "15Min"

def test_strategy_rows_include_off_rows(bot_conn):
    """Return every row, including the off manual and unknown seed rows"""
    register_strategy(bot_conn, "rsi_reversal", "15Min", "day")

    rows = get_strategy_rows(bot_conn)

    assert {"manual", "unknown", "rsi_reversal"} <= set(rows)

def test_seed_rows_are_off(bot_conn):
    """Turn the manual and unknown seed rows into off rows in migration 004"""
    rows = get_strategy_rows(bot_conn)

    assert rows["manual"]["mode"] == "off" and rows["unknown"]["mode"] == "off"

def test_unknown_mode_is_rejected(bot_conn):
    """Reject a mode that isn't off, shadow or live"""
    register_strategy(bot_conn, "rsi_reversal", "15Min", "day")

    with pytest.raises(pyodbc.IntegrityError, match="ck_strategies_mode"):
        as_admin(bot_conn, "UPDATE strategies SET mode = 'paused' WHERE strategy = 'rsi_reversal'")

def test_active_strategies_return_shadow_and_live_rows(bot_conn):
    """Return shadow and live rows with their mode and budget, and leave off rows out"""
    register_strategy(bot_conn, "rsi_reversal", "15Min", "day")
    register_strategy(bot_conn, "ema_cross", "15Min", "day")
    register_strategy(bot_conn, "vwap_bounce", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'live', budget = 5000 WHERE strategy = 'ema_cross'")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'vwap_bounce'")

    active = get_active_strategies(bot_conn)

    assert [(row["strategy"], row["mode"]) for row in active] == [("ema_cross", "live"), ("rsi_reversal", "shadow")]
    assert active[0]["budget"] == 5000

def test_off_strategy_is_returned_while_it_holds_positions(bot_conn):
    """Return an off strategy while it holds open positions, so its sells still run (STR-10, 6.5c D2)"""
    register_strategy(bot_conn, "vwap_bounce", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'vwap_bounce'")
    open_position(bot_conn, get_strategy_rows(bot_conn)["vwap_bounce"]["strategy_id"])

    active = get_active_strategies(bot_conn)

    assert [(row["strategy"], row["mode"]) for row in active] == [("vwap_bounce", "off")]

def test_off_strategy_holding_only_closed_positions_is_not_returned(bot_conn):
    """Stop returning an off strategy once it holds nothing (its positions closed), so it stops running"""
    register_strategy(bot_conn, "vwap_bounce", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'vwap_bounce'")
    closed_position(bot_conn, get_strategy_rows(bot_conn)["vwap_bounce"]["strategy_id"], "1.5",
                    datetime(2026, 11, 24, 15, 0))

    assert get_active_strategies(bot_conn) == []

def test_open_positions_are_counted_per_strategy(bot_conn):
    """Count only the given strategy's open positions"""
    register_strategy(bot_conn, "rsi_reversal", "15Min", "day")
    register_strategy(bot_conn, "ema_cross", "15Min", "day")
    rows = get_strategy_rows(bot_conn)
    open_position(bot_conn, rows["rsi_reversal"]["strategy_id"])

    assert count_open_positions(bot_conn, rows["rsi_reversal"]["strategy_id"]) == 1
    assert count_open_positions(bot_conn, rows["ema_cross"]["strategy_id"]) == 0

def test_bot_event_is_saved_with_strategy(bot_conn):
    """Save a bot event with its details, strategy and a database-filled time"""
    register_strategy(bot_conn, "rsi_reversal", "15Min", "day")
    strategy_id = get_strategy_rows(bot_conn)["rsi_reversal"]["strategy_id"]

    insert_bot_event(bot_conn, "strategy_skipped", details="rsi_reversal: test", strategy_id=strategy_id)

    row = bot_conn.execute("SELECT event_type, details, strategy_id, occurred_at FROM bot_events").fetchone()
    assert row.event_type == "strategy_skipped" and row.details == "rsi_reversal: test"
    assert row.strategy_id == strategy_id
    assert row.occurred_at is not None

def test_bot_event_details_hide_masked_values(bot_conn):
    """Save a bot event's details with every masked value hidden, as logs and alerts hide them"""
    mask("fake-event-secret-1")

    insert_bot_event(bot_conn, "startup", details="login with fake-event-secret-1 failed")

    row = bot_conn.execute("SELECT details FROM bot_events").fetchone()
    assert row.details == "login with ******** failed"

def test_bot_event_without_strategy_is_saved(bot_conn):
    """Save a bot event that isn't about a strategy"""
    insert_bot_event(bot_conn, "startup")

    row = bot_conn.execute("SELECT details, strategy_id FROM bot_events").fetchone()

    assert row.details is None and row.strategy_id is None
