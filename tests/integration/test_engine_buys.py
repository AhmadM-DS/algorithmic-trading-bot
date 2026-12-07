"""
test_engine_buys.py
Integration tests for the cycle's buys: reviewed and saved with their decision, sent as brackets at the
fresh price, counted as pending, and blocked when an order can't be saved
"""

#Standard Library
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

#Third Party Libraries
import pyodbc

#Local Imports
from cycle_samples import (NOW, PREVIOUS_CLOSE, Alpha, CycleConnection, LostOnSecond, at, buy_rows, criticals, inputs,
                           priced, saved_signals, seen_before, skip_codes)
from engine import run_cycle
from engine_samples import Buyer, FakeDataClient, Seller, TradingBroker, ny
from risk_samples import FakeBroker, add_strategy, open_position

def test_shadow_buy_is_saved_skipped_with_its_decision_and_price_check(bot_conn):
    """Save a shadow strategy's buy as skipped ("shadow"), with its risk decision and its price check"""
    add_strategy(bot_conn, name="buyer", mode="shadow")

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL")), seen_before())

    assert saved_signals(bot_conn) == [("buyer", "buy", "AAPL", False, 0, "shadow", 1, 1)]

def test_signal_and_data_health_rows_carry_the_plan_the_cycle_was_given(bot_conn):
    """Save the plan name from the cycle's inputs, not the constant, so a startup fallback is what's recorded"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    msft_missing = FakeDataClient("AAPL", prices={"AAPL": 3.0}, traded_at=NOW - timedelta(seconds=5))

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=msft_missing, watchlist=("AAPL", "MSFT"),
                     market_data_plan="test_plan"), seen_before())

    signal_plans = {row[0] for row in bot_conn.execute("SELECT market_data_plan FROM signals").fetchall()}
    health_plans = {row[0] for row in bot_conn.execute("SELECT market_data_plan FROM data_health").fetchall()}
    assert (signal_plans, health_plans) == ({"test_plan"}, {"test_plan"})

def test_live_buy_is_saved_approved(bot_conn):
    """Save a live strategy's buy as taken with the quantity risk approved, and no skip reason, and send it"""
    add_strategy(bot_conn, name="buyer", mode="live")
    broker = TradingBroker()

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    [(strategy, side, ticker, taken, quantity, code, decisions, reviews)] = saved_signals(bot_conn)
    assert (strategy, side, ticker, taken, code, decisions, reviews) == ("buyer", "buy", "AAPL", True, None, 1, 1)
    assert quantity > 0
    assert [buy[:2] for buy in broker.buys()] == [("AAPL", quantity)]

def test_sells_are_saved_before_buys_and_buys_follow_buy_order(bot_conn):
    """Save the sell first, then the buys by STRATEGY_PRIORITY (buyer listed, alpha after it), whatever order
    they came in"""
    for name in ("alpha", "buyer"):
        add_strategy(bot_conn, name=name, mode="shadow")
    open_position(bot_conn, add_strategy(bot_conn, name="seller", mode="shadow"), shares=5, ticker="MSFT")
    runnable = {"alpha": Alpha(), "buyer": Buyer(), "seller": Seller()}

    run_cycle(inputs(CycleConnection(bot_conn), runnable, data_client=priced("AAPL", "MSFT"),
                     broker=FakeBroker(positions={"MSFT": 5}), strategy_priority=["buyer"]), seen_before())

    assert [(row[0], row[1], row[2]) for row in saved_signals(bot_conn)] == [
        ("seller", "sell", "MSFT"), ("buyer", "buy", "AAPL"), ("alpha", "buy", "AAPL")]

def test_failed_save_blocks_buys_from_the_next_cycle(bot_conn):
    """Record a failed save in failed_writes and send nothing, so the next cycle's buy is saved skipped with
    database_write_failed"""
    add_strategy(bot_conn, name="buyer", mode="live")
    denied = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'risk_decisions'")
    broker, state = TradingBroker(), seen_before()
    run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO risk_decisions", denied), {"buyer": Buyer()},
                     data_client=priced("AAPL"), broker=broker), state)
    failed_after_first = set(state.failed_writes)

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker,
                     now=ny("2026-11-25 10:30:30").to_pydatetime()), state)

    assert (failed_after_first, saved_signals(bot_conn)[-1][5], state.failed_writes) == \
        ({"risk_decisions"}, "database_write_failed", set())
    assert broker.buys() == []

def test_approved_buys_are_sent_as_brackets_and_count_as_pending_for_the_next(bot_conn):
    """Send each approved buy as a bracket with its decision's shares and signal; the second sees the first pending"""
    for name in ("alpha", "buyer"):
        add_strategy(bot_conn, name=name, mode="live")
    broker = TradingBroker()

    run_cycle(inputs(CycleConnection(bot_conn), {"alpha": Alpha(), "buyer": Buyer()}, data_client=priced("AAPL"),
                     broker=broker), seen_before())

    [(first, _, first_sent, first_requested), (_, seen, second_sent, _)] = buy_rows(bot_conn)
    assert [buy[3:] for buy in broker.buys()] == [(Decimal("2.94"), Decimal("3.12"))] * 2
    assert (first > 0, first_sent, second_sent, first_requested) == (True, True, True, first)
    assert seen == first * 3.0

def test_rejected_buy_is_not_pending_for_the_next(bot_conn):
    """Leave a buy Alpaca rejected out of the next buy's exposure"""
    for name in ("alpha", "buyer"):
        add_strategy(bot_conn, name=name, mode="live")

    run_cycle(inputs(CycleConnection(bot_conn), {"alpha": Alpha(), "buyer": Buyer()}, data_client=priced("AAPL"),
                     broker=TradingBroker(reject_buys=True)), seen_before())

    assert [seen for _, seen, _, _ in buy_rows(bot_conn)] == [0.0, 0.0]

def test_failed_order_record_is_a_failed_write_and_nothing_is_sent(bot_conn):
    """Add "orders" to failed_writes when the order row can't be saved, and send nothing"""
    add_strategy(bot_conn, name="buyer", mode="live")
    denied = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'orders'")
    broker, state = TradingBroker(), seen_before()

    run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO orders", denied), {"buyer": Buyer()},
                     data_client=priced("AAPL"), broker=broker), state)

    assert (state.failed_writes, broker.buys()) == ({"orders"}, [])

def test_shadow_buy_never_reaches_place_order(bot_conn):
    """Send nothing and save no order for a shadow strategy's buy"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    broker = TradingBroker()

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    orders = bot_conn.execute("SELECT COUNT(order_id) FROM orders").fetchone()[0]
    assert (broker.buys(), orders) == ([], 0)

def test_buy_whose_order_answer_cannot_be_saved_blocks_the_rest_of_the_cycle(bot_conn):
    """Block the cycle's remaining buys when a buy reached Alpaca but its answer couldn't be saved, and record it as
    "order_answers" (a save after the send, which the orders probe never clears)"""
    for name in ("alpha", "buyer"):
        add_strategy(bot_conn, name=name, mode="live")
    denied = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'orders'")
    broker, state = TradingBroker(), seen_before()

    run_cycle(inputs(CycleConnection(bot_conn, "UPDATE orders SET alpaca_order_id", denied),
                     {"alpha": Alpha(), "buyer": Buyer()}, data_client=priced("AAPL"), broker=broker), state)

    assert (len(broker.buys()), saved_signals(bot_conn)[-1][5], state.failed_writes) == \
        (1, "database_write_failed", {"order_answers"})

def test_buy_whose_order_step_raises_blocks_the_rest_of_the_cycle(bot_conn, monkeypatch):
    """Block the cycle's remaining buys when sending an approved buy hits a bug (it may already be at Alpaca)"""
    def broken_place_order(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.orders.place_order", broken_place_order)
    for name in ("alpha", "buyer"):
        add_strategy(bot_conn, name=name, mode="live")

    run_cycle(inputs(CycleConnection(bot_conn), {"alpha": Alpha(), "buyer": Buyer()}, data_client=priced("AAPL"),
                     broker=TradingBroker()), seen_before())

    assert saved_signals(bot_conn)[-1][5] == "database_write_failed"

def test_buy_still_open_at_alpaca_skips_the_next_candles_buy(bot_conn):
    """Skip the next candle's buy as open_order while the last one is still working at Alpaca: one buy, not two"""
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, state = TradingBroker(), seen_before()

    for time in ("10:15:30", "10:30:30"):
        run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker,
                         now=at(time)), state)

    assert (len(broker.buys()), "open_order" in skip_codes(bot_conn)) == (1, True)

def test_buy_is_sent_at_the_fresh_trade_price(bot_conn):
    """Send a buy at the fresh latest trade ($3.02), not the signal's $3.00"""
    add_strategy(bot_conn, name="buyer", mode="live")
    data_client = FakeDataClient("AAPL", prices={"AAPL": 3.02}, traded_at=NOW - timedelta(seconds=5))

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=data_client, broker=TradingBroker()),
              seen_before())

    [row] = bot_conn.execute("SELECT request_price FROM orders WHERE side = 'buy' AND parent_order_id IS NULL"
                             ).fetchall()
    assert row.request_price == Decimal("3.02")

def test_buy_skipped_by_place_order_is_not_pending_for_the_next(bot_conn, monkeypatch):
    """Leave a buy place_order skipped out of the next buy's exposure"""
    monkeypatch.setattr("engine.orders.place_order", lambda *args, **kwargs: SimpleNamespace(status="skipped"))
    for name in ("alpha", "buyer"):
        add_strategy(bot_conn, name=name, mode="live")

    run_cycle(inputs(CycleConnection(bot_conn), {"alpha": Alpha(), "buyer": Buyer()}, data_client=priced("AAPL"),
                     broker=TradingBroker()), seen_before())

    assert [seen for _, seen, _, _ in buy_rows(bot_conn)] == [0.0, 0.0]

def test_live_buy_whose_candle_is_run_again_reaches_alpaca_once(bot_conn, monkeypatch):
    """Send one buy when the review failed on the first tick and the candle runs again on the next"""
    import engine.cycle
    real, calls = engine.cycle.review_candidates, []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr("engine.cycle.review_candidates", fails_once)
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, state = TradingBroker(), seen_before()

    for time in ("10:15:30", "10:15:50"):
        run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker,
                         now=at(time)), state)

    assert len(broker.buys()) == 1

def test_strategy_whose_order_went_out_does_not_run_its_candle_again_after_a_lost_connection(bot_conn):
    """Remember a strategy's candle before its order goes out, so a connection lost later in the cycle can't send
    the same buy again next tick (the first may have filled); a strategy whose order never went out runs it again"""
    for name in ("alpha", "buyer"):
        add_strategy(bot_conn, name=name, mode="live")
    broker, state = TradingBroker(), seen_before()

    run_cycle(inputs(LostOnSecond(bot_conn, "INSERT INTO signals"), {"alpha": Alpha(), "buyer": Buyer()},
                     data_client=priced("AAPL"), broker=broker), state)

    assert (len(broker.buys()), state.last_candle["alpha"], state.last_candle["buyer"]) == \
        (1, ny("2026-11-25 10:15"), PREVIOUS_CLOSE)
