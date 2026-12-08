"""
test_strategy_registry.py
Integration tests for strategies/registry.py against noctis_test
"""

#Standard Library
from datetime import date, datetime

#Local Imports
from strategies.base import Strategy
from strategies.registry import load_strategies, skip_alert
from storage.orders import insert_order
from storage.strategies import get_strategy_rows, register_strategy
from storage.watchlist import get_or_create_ticker

DELAYED_PROFILE = {"feed": "sip", "lag_minutes": 15, "min_time_frame_minutes": 15}

class RsiStrategy(Strategy):
    """Fake valid day strategy"""
    NAME = "rsi_test"
    TIME_FRAME = "15Min"
    DEFAULT_HOLDING_TYPE = "day"
    LOOKBACK_WINDOW = 20
    VERSION = "1.0.0"

    def generate_signal(self, ticker, candles, position):
        return None

class EmaStrategy(RsiStrategy):
    """Fake second valid day strategy"""
    NAME = "ema_test"

class BrokenStrategy(RsiStrategy):
    """Fake strategy that fails check_settings"""
    NAME = "broken_test"
    TIME_FRAME = "5Min"

class CrashingCheckStrategy(RsiStrategy):
    """Fake strategy whose check_settings raises a bug, not a ValueError"""
    NAME = "crashing_test"

    def check_settings(self, profile):
        raise KeyError("lookback")

class CopiedNameStrategy(RsiStrategy):
    """Fake strategy that reuses RsiStrategy's NAME"""

def as_admin(conn, sql, params=()):
    """Run one statement as the admin (the bot has no UPDATE on strategies), then switch back"""
    conn.execute("REVERT;")
    conn.execute(sql, params)
    conn.execute("EXECUTE AS USER = 'test_bot';")

def skip_events(conn):
    """Return every strategy_skipped event"""
    return conn.execute("SELECT details, strategy_id FROM bot_events "
                        "WHERE event_type = 'strategy_skipped' ORDER BY bot_event_id").fetchall()

def test_new_strategy_is_registered_and_can_run(bot_conn):
    """Register a new strategy (shadow, budget 0) and include it in runnable"""
    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)

    row = get_strategy_rows(bot_conn)["rsi_test"]

    assert list(runnable) == ["rsi_test"] and skipped == []
    assert row["mode"] == "shadow" and row["budget"] == 0

def test_matching_strategy_runs_without_registering_again(bot_conn):
    """Run a strategy whose class matches its row, without a second insert"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)

    assert list(runnable) == ["rsi_test"] and skipped == []
    assert bot_conn.execute("SELECT COUNT(*) FROM strategies WHERE strategy = 'rsi_test'").fetchone()[0] == 1

def test_row_mismatch_skips_only_that_strategy(bot_conn):
    """Skip a strategy whose row has a different time frame and keep running the others"""
    load_strategies(bot_conn, [RsiStrategy(), EmaStrategy()], DELAYED_PROFILE)
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy(), EmaStrategy()], DELAYED_PROFILE)

    assert list(runnable) == ["ema_test"]
    assert skipped[0]["name"] == "rsi_test"
    assert skipped[0]["reason"] == "TIME_FRAME is '15Min' in the class but '30Min' in the strategies table"

def test_every_row_difference_is_reported(bot_conn):
    """Report a time frame and a holding type difference together"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min', default_holding_type = 'swing' "
                       "WHERE strategy = 'rsi_test'")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)

    assert "TIME_FRAME is '15Min'" in skipped[0]["reason"]
    assert "DEFAULT_HOLDING_TYPE is 'day'" in skipped[0]["reason"]

def test_skip_saves_bot_event_with_strategy_id(bot_conn):
    """Save one strategy_skipped event pointing at the skipped strategy's row"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)

    events = skip_events(bot_conn)
    assert len(events) == 1
    assert events[0].strategy_id == get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"]
    assert events[0].details.startswith("rsi_test: TIME_FRAME is '15Min'")

def test_failed_check_settings_skips_without_registering(bot_conn):
    """Skip a strategy that fails check_settings and don't give it a row"""
    runnable, skipped = load_strategies(bot_conn, [RsiStrategy(), BrokenStrategy()], DELAYED_PROFILE)

    assert list(runnable) == ["rsi_test"]
    assert skipped[0]["name"] == "broken_test"
    assert "TIME_FRAME '5Min' is shorter than the market data plan's minimum" in skipped[0]["reason"]
    assert "broken_test" not in get_strategy_rows(bot_conn)
    assert skip_events(bot_conn)[0].strategy_id is None

def test_shared_name_skips_both_classes(bot_conn):
    """Skip every class that shares a NAME, so two strategies never share one row"""
    runnable, skipped = load_strategies(bot_conn, [RsiStrategy(), CopiedNameStrategy()], DELAYED_PROFILE)

    assert runnable == {}
    assert [skip["name"] for skip in skipped] == ["rsi_test", "rsi_test"]
    assert "used by more than one strategy class" in skipped[0]["reason"]

def test_shared_name_reason_lists_every_class(bot_conn):
    """Name every class that shares the NAME, so the alert says which classes to fix"""
    runnable, skipped = load_strategies(bot_conn, [RsiStrategy(), CopiedNameStrategy()], DELAYED_PROFILE)

    assert skipped[0]["reason"] == "NAME 'rsi_test' is used by more than one strategy class (RsiStrategy, CopiedNameStrategy)"

def test_live_row_without_class_is_reported(bot_conn):
    """Report a live row that no strategy class uses"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'live' WHERE strategy = 'deleted_test'")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)

    assert list(runnable) == ["rsi_test"]
    assert skipped[0]["name"] == "deleted_test"
    assert skipped[0]["reason"] == "is in live mode in the strategies table but no strategy class has this name"

def test_shadow_row_without_class_is_reported(bot_conn):
    """Report a shadow row that no strategy class uses"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")

    runnable, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE)

    assert [skip["name"] for skip in skipped] == ["deleted_test"]
    assert skipped[0]["reason"].startswith("is in shadow mode")

def test_off_rows_without_class_are_ignored(bot_conn):
    """Leave off rows with no class alone (e.g. the manual and unknown seed rows)"""
    runnable, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE)

    assert runnable == {} and skipped == []

def test_skip_counts_open_positions(bot_conn):
    """Count a skipped strategy's open positions so the alert can warn about them"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)
    strategy_id = get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"]
    ticker_id = get_or_create_ticker(bot_conn, "AAPL", date(2026, 10, 19))
    bot_conn.execute("INSERT INTO positions (time_frame, holding_type, opened_at, [status], entry_quantity, "
                     "avg_entry_price, strategy_id, ticker_id) VALUES ('15Min', 'day', ?, 'open', 10, 100, ?, ?)",
                     (datetime(2026, 10, 19, 14, 0), strategy_id, ticker_id))
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    runnable, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)

    assert skipped[0]["open_positions"] == 1

def held_position(conn, strategy_id: int):
    """Save one open day position of 10 AAPL for the strategy"""
    ticker_id = get_or_create_ticker(conn, "AAPL", date(2026, 10, 19))
    conn.execute("INSERT INTO positions (time_frame, holding_type, opened_at, [status], entry_quantity, "
                 "avg_entry_price, strategy_id, ticker_id) VALUES ('15Min', 'day', ?, 'open', 10, 100, ?, ?)",
                 (datetime(2026, 10, 19, 14, 0), strategy_id, ticker_id))

def test_skip_counts_working_buy_orders(bot_conn):
    """Count a skipped strategy's buys still working at Alpaca (a bracket buy that fills after the skip opens a
    position no sell signal reaches) and not its finished ones (6.5c D3)"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)
    strategy_id = get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"]
    ticker_id = get_or_create_ticker(bot_conn, "AAPL", date(2026, 10, 19))
    for number, status in enumerate(("accepted", "filled", "canceled")):
        insert_order(bot_conn, client_order_id=f"buy-{number}", side="buy", quantity=5, order_type="market",
                     time_in_force="day", submitted_at=datetime(2026, 10, 19, 14, 0), status=status,
                     strategy_id=strategy_id, ticker_id=ticker_id)
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    _, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)

    assert skipped[0]["working_buys"] == 1

def test_off_row_without_class_holding_positions_is_skipped(bot_conn):
    """Skip and report an off row with no class while it holds positions: its sells can't run (6.5c D2, L-2)"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'deleted_test'")
    held_position(bot_conn, get_strategy_rows(bot_conn)["deleted_test"]["strategy_id"])

    runnable, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE)

    assert [(skip["name"], skip["reason"], skip["open_positions"]) for skip in skipped] == [
        ("deleted_test", "is in off mode in the strategies table but no strategy class has this name", 1)]

def working_order(conn, strategy_id: int, number: int, side="buy", parent_order_id=None) -> int:
    """Save one accepted order of the strategy (a bracket leg when parent_order_id is given); returns its order_id"""
    return insert_order(conn, client_order_id=f"order-{number}", side=side, quantity=5, order_type="market",
                        time_in_force="day", submitted_at=datetime(2026, 10, 19, 14, 0), status="accepted",
                        strategy_id=strategy_id, ticker_id=get_or_create_ticker(conn, "AAPL", date(2026, 10, 19)),
                        parent_order_id=parent_order_id)

def test_off_row_without_class_with_a_working_buy_is_skipped(bot_conn):
    """Skip and report an off row with no class while one of its buys still works: if it fills, its sells can't run"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'deleted_test'")
    working_order(bot_conn, get_strategy_rows(bot_conn)["deleted_test"]["strategy_id"], 1)

    _, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE)

    assert [(skip["name"], skip["open_positions"], skip["working_buys"]) for skip in skipped] == [
        ("deleted_test", 0, 1)]

def test_off_row_without_class_holding_nothing_is_not_skipped(bot_conn):
    """Leave an off row with no class alone while it holds nothing and has no buy working"""
    register_strategy(bot_conn, "deleted_test", "15Min", "day")
    as_admin(bot_conn, "UPDATE strategies SET mode = 'off' WHERE strategy = 'deleted_test'")

    _, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE)

    assert skipped == []

def test_working_sells_and_bracket_legs_are_not_counted_as_working_buys(bot_conn):
    """Count only a strategy's own buy orders still working, not its sells or a buy's bracket legs"""
    load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)
    strategy_id = get_strategy_rows(bot_conn)["rsi_test"]["strategy_id"]
    parent = working_order(bot_conn, strategy_id, 1)
    working_order(bot_conn, strategy_id, 2, side="sell", parent_order_id=parent)
    working_order(bot_conn, strategy_id, 3, side="sell")
    as_admin(bot_conn, "UPDATE strategies SET time_frame = '30Min' WHERE strategy = 'rsi_test'")

    _, skipped = load_strategies(bot_conn, [RsiStrategy()], DELAYED_PROFILE)

    assert skipped[0]["working_buys"] == 1

def test_seeded_manual_row_holding_positions_is_never_skipped(bot_conn):
    """Leave the manual and unknown seed rows alone even while they hold positions: they never have a class"""
    held_position(bot_conn, get_strategy_rows(bot_conn)["manual"]["strategy_id"])
    held_position(bot_conn, get_strategy_rows(bot_conn)["unknown"]["strategy_id"])

    runnable, skipped = load_strategies(bot_conn, [], DELAYED_PROFILE)

    assert skipped == []

def test_skip_alert_names_working_buys():
    """Warn about a skipped strategy's working buys: if one fills, its sells won't run"""
    message = skip_alert([{"name": "rsi_test", "reason": "bad settings", "open_positions": 0, "working_buys": 2}])

    assert ("- rsi_test: bad settings. It has 2 buy order(s) still working: if one fills, its sells won't run until "
            "this is fixed.") in message

def test_skip_alert_lists_every_skip_and_open_positions():
    """Build one message naming every skipped strategy and warning about open positions"""
    skipped = [{"name": "rsi_test", "reason": "TIME_FRAME is '15Min' in the class but '30Min' in the strategies table",
                "open_positions": 2, "working_buys": 0},
               {"name": "broken_test", "reason": "bad settings", "open_positions": 0, "working_buys": 0}]

    message = skip_alert(skipped)

    assert message.startswith("2 strategy(s) skipped at startup. The others are running.")
    assert "- rsi_test: TIME_FRAME is '15Min'" in message
    assert "It holds 2 open position(s): its sells won't run until this is fixed." in message
    assert "- broken_test: bad settings\n" in message

def test_skip_alert_is_none_when_nothing_skipped():
    """Return None so the caller sends nothing when every strategy loaded"""
    assert skip_alert([]) is None

def test_strategy_whose_check_raises_a_bug_is_skipped_and_the_others_load(bot_conn):
    """Skip a strategy whose check_settings raises something other than ValueError, with the error as its reason,
    and still load the others"""

    runnable, skipped = load_strategies(bot_conn, [CrashingCheckStrategy(), RsiStrategy()], DELAYED_PROFILE)

    assert list(runnable) == ["rsi_test"]
    assert [(skip["name"], skip["reason"]) for skip in skipped] == [
        ("crashing_test", "check_settings raised KeyError: 'lookback'")]
