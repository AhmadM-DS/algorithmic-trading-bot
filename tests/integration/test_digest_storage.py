"""
test_digest_storage.py
Integration tests for what the digests read: fills, untaken signals and open positions per strategy
"""

#Standard Library
from datetime import date, timedelta
from decimal import Decimal

#Local Imports
from digest_samples import (ELEVEN, TEN, add_data_check, add_event, add_fill, add_heartbeat, add_skipped_signal,
                            add_strategy, close, label_shadow_buy)
from storage.digests import (ShadowResult, data_health_counts, day_events, day_results, fill_counts,
                             open_position_counts, rate_limit_low, shadow_results, signal_counts)

def test_fills_are_counted_per_strategy_holding_type_and_side(bot_conn):
    """Count each strategy's buys and sells filled in the window, by holding type"""
    momentum, swing = add_strategy(bot_conn, "momentum"), add_strategy(bot_conn, "breakout")
    position = add_fill(bot_conn, momentum, "buy", TEN + timedelta(minutes=5))
    add_fill(bot_conn, momentum, "sell", TEN + timedelta(minutes=20), position_id=position)
    add_fill(bot_conn, momentum, "buy", TEN + timedelta(minutes=30))
    add_fill(bot_conn, swing, "buy", TEN + timedelta(minutes=40), holding_type="swing")

    counts = fill_counts(bot_conn, TEN, ELEVEN)

    assert sorted(counts) == [("breakout", "swing", "buy", 1), ("momentum", "day", "buy", 2),
                              ("momentum", "day", "sell", 1)]

def test_fills_outside_the_window_are_left_out(bot_conn):
    """Count a fill at the window's start and leave out one at its end (the next window's) and one before"""
    momentum = add_strategy(bot_conn, "momentum")
    add_fill(bot_conn, momentum, "buy", TEN)
    add_fill(bot_conn, momentum, "buy", ELEVEN)
    add_fill(bot_conn, momentum, "buy", TEN - timedelta(seconds=1))

    assert fill_counts(bot_conn, TEN, ELEVEN) == [("momentum", "day", "buy", 1)]

def test_corrected_fill_is_counted_once(bot_conn):
    """Count a fill and its correction as one fill (v_trades_current)"""
    momentum = add_strategy(bot_conn, "momentum")
    position = add_fill(bot_conn, momentum, "buy", TEN + timedelta(minutes=5))
    trade_id, order_id = bot_conn.execute("SELECT trade_id, order_id FROM trades WHERE position_id = ?",
                                          position).fetchone()
    bot_conn.execute("INSERT INTO trades (alpaca_fill_id, side, quantity, filled_at, fill_price, time_frame, "
                     "position_id, order_id, corrects_trade_id) "
                     "SELECT NULL, side, 4, filled_at, fill_price, time_frame, position_id, order_id, trade_id "
                     "FROM trades WHERE trade_id = ?", trade_id)

    assert fill_counts(bot_conn, TEN, ELEVEN) == [("momentum", "day", "buy", 1)]

def test_untaken_signals_are_counted_by_their_first_skip_reason(bot_conn):
    """Count the window's untaken signals per strategy, holding type, side and first skip reason; taken ones and
    other windows are left out"""
    momentum = add_strategy(bot_conn, "momentum", mode="shadow")
    add_skipped_signal(bot_conn, momentum, "shadow", TEN + timedelta(minutes=1))
    add_skipped_signal(bot_conn, momentum, "shadow", TEN + timedelta(minutes=2))
    add_skipped_signal(bot_conn, momentum, "shadow", TEN + timedelta(minutes=3), side="sell")
    add_skipped_signal(bot_conn, momentum, "cooldown", TEN + timedelta(minutes=4))
    add_skipped_signal(bot_conn, momentum, "shadow", ELEVEN)

    counts = signal_counts(bot_conn, TEN, ELEVEN)

    assert sorted(counts) == [("momentum", "day", "buy", "cooldown", 1), ("momentum", "day", "buy", "shadow", 2),
                              ("momentum", "day", "sell", "shadow", 1)]

def test_open_positions_are_counted_per_strategy_and_holding_type(bot_conn):
    """Count each strategy's open positions now; a closed one is left out"""
    momentum = add_strategy(bot_conn, "momentum")
    add_fill(bot_conn, momentum, "buy", TEN)
    add_fill(bot_conn, momentum, "buy", TEN, ticker="MSFT")
    closed = add_fill(bot_conn, momentum, "buy", TEN, ticker="NVDA")
    add_fill(bot_conn, momentum, "sell", TEN, position_id=closed, ticker="NVDA")
    bot_conn.execute("UPDATE positions SET [status] = 'closed', closed_at = ?, exit_reason = 'signal', "
                     "realized_pnl = 0 WHERE position_id = ?", (TEN.replace(tzinfo=None), closed))

    assert open_position_counts(bot_conn) == {("momentum", "day"): 2}

DAY_START, DAY_END = TEN - timedelta(hours=10), TEN + timedelta(hours=14)
"""Wednesday Nov 25 2026, midnight to midnight New York"""

def test_day_results_are_each_strategys_closed_positions_wins_and_pnl(bot_conn):
    """Return v_strategy_daily_pnl's row per strategy and holding type for one New York date"""
    momentum = add_strategy(bot_conn, "momentum")
    won = add_fill(bot_conn, momentum, "buy", TEN)
    lost = add_fill(bot_conn, momentum, "buy", TEN, ticker="MSFT")
    close(bot_conn, won, ELEVEN, "12.5")
    close(bot_conn, lost, ELEVEN, "-4")
    close(bot_conn, add_fill(bot_conn, momentum, "buy", TEN - timedelta(days=1)), ELEVEN - timedelta(days=1), "9")

    assert day_results(bot_conn, date(2026, 11, 25)) == [("momentum", "day", 2, 1, Decimal("8.5000"))]

def test_day_events_are_the_chosen_types_in_the_window_oldest_first(bot_conn):
    """Return (event_type, details) of the chosen types in the window, oldest first"""
    add_event(bot_conn, "kill_switch", "Account down 5%", TEN)
    add_event(bot_conn, "job_failed", "digests: down", TEN + timedelta(minutes=5))
    add_event(bot_conn, "digest_sent", "trades ...", TEN)
    add_event(bot_conn, "job_failed", "yesterday", DAY_START - timedelta(minutes=1))

    events = day_events(bot_conn, DAY_START, DAY_END, ("kill_switch", "job_failed"))

    assert events == [("kill_switch", "Account down 5%"), ("job_failed", "digests: down")]

def test_rate_limit_low_is_the_bots_least_remaining_and_most_calls(bot_conn):
    """Return the bot's lowest rate_limit_remaining and highest api_calls in the window; other processes and
    readings that failed are left out"""
    add_heartbeat(bot_conn, TEN, api_calls=20, rate_limit_remaining=180)
    add_heartbeat(bot_conn, ELEVEN, api_calls=45, rate_limit_remaining=150)
    add_heartbeat(bot_conn, ELEVEN, api_calls=0, rate_limit_remaining=None)
    add_heartbeat(bot_conn, ELEVEN, api_calls=99, rate_limit_remaining=10, process="fill_stream")

    assert rate_limit_low(bot_conn, DAY_START, DAY_END) == (150, 45)

def test_rate_limit_low_without_heartbeats_is_unknown(bot_conn):
    """Return (None, None) for a window with no heartbeats"""

    assert rate_limit_low(bot_conn, DAY_START, DAY_END) == (None, None)

def test_data_health_counts_are_per_status_in_the_window(bot_conn):
    """Count the window's data checks by status"""
    add_data_check(bot_conn, TEN, "warn")
    add_data_check(bot_conn, TEN, "bad")
    add_data_check(bot_conn, ELEVEN, "warn", ticker="MSFT")
    add_data_check(bot_conn, DAY_END, "bad")

    assert data_health_counts(bot_conn, DAY_START, DAY_END) == {"bad": 1, "warn": 2}

def test_shadow_results_count_labels_and_how_each_trade_ended(bot_conn):
    """Count the window's shadow buys per strategy: wins, losses, still waiting, taken off the list, and each exit"""
    momentum = add_strategy(bot_conn, "momentum", mode="shadow")
    buys = [add_skipped_signal(bot_conn, momentum, "shadow", TEN + timedelta(minutes=minute)) for minute in range(6)]
    label_shadow_buy(bot_conn, buys[0], pnl="3", exit_reason="take_profit")
    label_shadow_buy(bot_conn, buys[1], pnl="-2", exit_reason="stop_loss")
    label_shadow_buy(bot_conn, buys[2], pnl="0", exit_reason="end_of_day")
    label_shadow_buy(bot_conn, buys[3], pnl="1")
    label_shadow_buy(bot_conn, buys[4], status="skipped")
    add_skipped_signal(bot_conn, momentum, "shadow", TEN, side="sell")
    add_skipped_signal(bot_conn, momentum, "shadow", DAY_END)

    assert shadow_results(bot_conn, DAY_START, DAY_END) == [
        ShadowResult("momentum", "day", buys=6, wins=2, losses=2, waiting=1, off_list=1, take_profit=1, stop_loss=1,
                     end_of_day=1)]
