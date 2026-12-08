"""
test_engine_sells.py
Integration tests for the cycle's sells: signal sells, sells without a risk snapshot (D10), the one
share count shared with the exit sweep, and what happens when a close fails partway
"""

#Standard Library
from datetime import datetime

#Third Party Libraries
import pyodbc
import pytest
import requests

#Local Imports
from cycle_samples import (ANSWER_DENIED, ANSWER_SQL, LOST, PROBE_DENIED, SIGNALS_DENIED, BadPriceSeller,
                           CycleConnection, Notes, OneShareRead, OtherSeller, SoldByHand, at, cancelled, criticals,
                           held_by_seller, inputs, priced, saved_signals, seen_before, sell_order, sell_rows,
                           two_holders, two_positions)
from engine import CycleState, run_cycle
from engine_samples import Buyer, FakeDataClient, Seller, TradingBroker, ny
from execution.broker import BrokerUnavailable, OrderRejected
from exit_samples import bracket_position
from risk_samples import add_strategy

READ_DENIED = pyodbc.ProgrammingError("42000", "The SELECT permission was denied on the object 'v_open_positions'")
"""A database error reading positions that isn't a lost connection"""

def test_approved_sell_closes_the_position_with_its_signal_and_clears_a_failed_order_write(bot_conn):
    """Close the position through close_position with its signal, and let that saved order clear "orders" (the
    orders probe can't, so only the sell does)"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    state.failed_writes.add("orders")

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     probe_error=PROBE_DENIED), state)

    assert (broker.sells(), sell_order(bot_conn), state.failed_writes) == ([("AAPL", 10)], (True, "signal", 10), set())

def test_sell_that_saves_in_full_clears_a_failed_order_answer_write(bot_conn):
    """Clear "order_answers" (and "orders") once a sell's order and answer both save"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    state.failed_writes.update({"orders", "order_answers"})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     probe_error=PROBE_DENIED), state)

    assert (broker.sells(), state.failed_writes) == ([("AAPL", 10)], set())

class FailsOnce(CycleConnection):
    """A CycleConnection whose failing statement fails only the first time"""

    def _check(self, sql):
        try:
            super()._check(sql)
        except pyodbc.Error:
            self.sql = "never runs"
            raise

def test_sell_that_saves_in_full_never_clears_an_order_answer_write_from_its_own_cycle(bot_conn):
    """Keep "order_answers" failing when the first position's cancels couldn't be saved and the second position's
    sell then saved in full in the same cycle, so DB-20 alerts it after the cycle"""
    broker, state = TradingBroker(two_positions(bot_conn), positions={"AAPL": 20}), seen_before()
    denied = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'orders'")

    run_cycle(inputs(FailsOnce(bot_conn, "UPDATE orders SET alpaca_order_id = COALESCE", denied),
                     {"seller": Seller()}, data_client=priced("AAPL"), broker=broker), state)

    assert (broker.sells(), state.failed_writes) == ([("AAPL", 10)], {"order_answers"})

def test_signal_sell_whose_cancels_cannot_be_saved_records_a_failed_order_answer_write(bot_conn):
    """Record "order_answers" (never cleared by the orders probe) when a signal sell's legs were cancelled at Alpaca
    but saving their answers failed, and send no sell"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    denied = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'orders'")

    run_cycle(inputs(CycleConnection(bot_conn, "UPDATE orders SET alpaca_order_id = COALESCE", denied),
                     {"seller": Seller()}, data_client=priced("AAPL"), broker=broker), state)

    assert (broker.sells(), state.failed_writes) == ([], {"order_answers"})

def test_sell_without_a_snapshot_is_saved_taken_and_sent(bot_conn):
    """With no risk snapshot, save a held sell as taken with the shares held and send it through close_position"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10}, account_error=True)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert saved_signals(bot_conn) == [("seller", "sell", "AAPL", True, 10, None, 0, 0)]
    assert (broker.sells(), sell_order(bot_conn)) == ([("AAPL", 10)], (True, "signal", 10))

def test_sell_without_a_snapshot_after_the_close_is_saved_skipped_and_not_sent(bot_conn):
    """With no snapshot and the market closed, save the sell skipped as market_closed, send nothing, and alert it as
    the reviewed path does"""
    sample = held_by_seller(bot_conn)
    broker, notes = TradingBroker(sample["orders"], positions={"AAPL": 10}, account_error=True), Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     notes=notes, now=ny("2026-11-25 16:00:30").to_pydatetime()), seen_before())

    assert saved_signals(bot_conn) == [("seller", "sell", "AAPL", False, 0, "market_closed", 0, 0)]
    assert broker.sells() == []
    assert ("critical", "Sell of AAPL for seller skipped: the market is closed. If it's a day position it stays "
                        "open overnight with only its bracket stop; check the account.") in notes.sent

def test_signal_sell_of_two_positions_never_sells_more_than_alpaca_holds(bot_conn):
    """Sell 10 then only the 5 left when two 10-share positions meet 15 shares at Alpaca: never a short"""
    broker = TradingBroker(two_positions(bot_conn), positions={"AAPL": 15})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert broker.sells() == [("AAPL", 10), ("AAPL", 5)]

def test_sell_without_a_snapshot_never_sells_more_than_alpaca_holds(bot_conn):
    """Share one count across positions on the no-snapshot path too"""
    broker = TradingBroker(two_positions(bot_conn), positions={"AAPL": 15}, account_error=True)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert broker.sells() == [("AAPL", 10), ("AAPL", 5)]

def test_exit_sweep_and_signal_sell_share_one_count(bot_conn):
    """Let one strategy's signal sell see what the sweep sold for another this cycle: 10, then only the 5 left"""
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, number=1, opened_at=datetime(2026, 11, 24, 15, 0))
    seller_id = add_strategy(bot_conn, name="seller", mode="live")
    today = bracket_position(bot_conn, seller_id, shares=10, number=2, opened_at=datetime(2026, 11, 25, 15, 0))
    broker = TradingBroker(leftover["orders"] + today["orders"], positions={"AAPL": 15})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert broker.sells() == [("AAPL", 10), ("AAPL", 5)]

def test_sell_goes_out_when_the_order_facts_cannot_be_read(bot_conn):
    """Send a held sell through the no-snapshot path when the pre-order facts fail, and alert once"""
    sample = held_by_seller(bot_conn)
    denied = pyodbc.ProgrammingError("42000", "The SELECT permission was denied on the object 'orders'")
    conn = CycleConnection(bot_conn, "SELECT o.strategy_id, t.ticker, o.side FROM orders", denied)
    broker, notes = TradingBroker(sample["orders"], positions={"AAPL": 10}), Notes()

    run_cycle(inputs(conn, {"seller": Seller()}, data_client=priced("AAPL"), broker=broker, notes=notes),
              seen_before())

    assert broker.sells() == [("AAPL", 10)]
    assert saved_signals(bot_conn) == [("seller", "sell", "AAPL", True, 10, None, 0, 0)]
    assert [message[:38] for _, message in notes.sent] == ["Order facts unavailable: Couldn't read"]

def test_sell_goes_out_when_its_signal_cannot_be_saved(bot_conn):
    """Still close the position (with no signal_id) when the sell's own signal save fails; record the failed write"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()

    run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO signals (", SIGNALS_DENIED), {"seller": Seller()},
                     data_client=priced("AAPL"), broker=broker), state)

    assert (broker.sells(), sell_rows(bot_conn), state.failed_writes) == \
        ([("AAPL", 10)], [(None, "signal", 10)], {"signals"})

def test_sell_goes_out_when_buy_order_is_invalid(bot_conn):
    """Send the sells even when BUY_ORDER names no rule, since only buys are ordered by it"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     buy_order="bogus"), seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_sell_without_a_snapshot_goes_out_when_its_signal_cannot_be_saved(bot_conn):
    """Still close the position on the no-snapshot path when the signal save fails"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10}, account_error=True)

    run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO signals (", SIGNALS_DENIED), {"seller": Seller()},
                     data_client=priced("AAPL"), broker=broker), seen_before())

    assert (broker.sells(), sell_rows(bot_conn)) == ([("AAPL", 10)], [(None, "signal", 10)])

def test_sell_goes_out_when_the_price_outage_cannot_be_recorded(bot_conn):
    """Keep reviewing (and selling) when saving the latest-price outage fails: it's a monitoring write"""
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="shadow")
    denied = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'bot_events'")
    data_client = FakeDataClient("AAPL", price_error=requests.exceptions.ConnectionError("down"))
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})
    runnable = {"seller": Seller(), "buyer": Buyer()}

    run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO bot_events", denied), runnable,
                     data_client=data_client, broker=broker), seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_exit_sell_that_saves_its_order_clears_a_failed_order_write(bot_conn):
    """Clear "orders" once the exit sweep saves an order row, so buys aren't blocked until a restart (the orders
    probe can't, so only the sweep does)"""
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, number=1, opened_at=datetime(2026, 11, 24, 15, 0))
    broker, state = TradingBroker(leftover["orders"], positions={"AAPL": 10}), seen_before()
    state.failed_writes.add("orders")

    run_cycle(inputs(CycleConnection(bot_conn), {}, broker=broker, probe_error=PROBE_DENIED), state)

    assert (broker.sells(), state.failed_writes) == ([("AAPL", 10)], set())

def test_exit_sell_that_saves_in_full_clears_a_failed_order_answer_write(bot_conn):
    """Clear "order_answers" (and "orders") once the exit sweep saves a sell in full: with buys blocked, a sell is
    the only way it clears short of a restart"""
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, number=1, opened_at=datetime(2026, 11, 24, 15, 0))
    broker, state = TradingBroker(leftover["orders"], positions={"AAPL": 10}), seen_before()
    state.failed_writes.update({"orders", "order_answers"})

    run_cycle(inputs(CycleConnection(bot_conn), {}, broker=broker, probe_error=PROBE_DENIED), state)

    assert (broker.sells(), state.failed_writes) == ([("AAPL", 10)], set())

def test_shadow_sell_without_a_snapshot_is_saved_skipped_and_not_sent(bot_conn):
    """Follow risk's rule on the no-snapshot path too: a shadow strategy's sell is saved skipped as shadow and never
    sent"""
    sample = held_by_seller(bot_conn, mode="shadow")
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10}, account_error=True)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert saved_signals(bot_conn) == [("seller", "sell", "AAPL", False, 0, "shadow", 0, 0)]
    assert broker.sells() == []

def test_sell_without_a_snapshot_is_saved_with_what_alpaca_holds(bot_conn):
    """Save a no-snapshot sell with the shares it really sells: the database's or Alpaca's, whichever is fewer"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 6}, account_error=True)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert (saved_signals(bot_conn), broker.sells()) == ([("seller", "sell", "AAPL", True, 6, None, 0, 0)],
                                                         [("AAPL", 6)])

def test_sell_without_a_snapshot_of_shares_alpaca_does_not_hold_is_saved_skipped(bot_conn):
    """Save a no-snapshot sell skipped as nothing_to_sell when Alpaca holds none of the ticker, and send nothing"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={}, account_error=True)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert (saved_signals(bot_conn), broker.sells()) == ([("seller", "sell", "AAPL", False, 0, "nothing_to_sell",
                                                           0, 0)], [])

def test_sell_without_a_snapshot_or_share_counts_is_not_saved_or_sent(bot_conn):
    """Neither save nor send a no-snapshot sell when Alpaca can't give share counts: nothing could decide it"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], account_error=True, positions_error=BrokerUnavailable("timed out"))

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert (saved_signals(bot_conn), broker.sells()) == ([], [])

def test_sell_with_a_bad_entry_price_still_closes_the_position(bot_conn):
    """Save and send a sell whose entry price is NaN: a sell needs no price, so it's never lost to one"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": BadPriceSeller()}, data_client=priced("AAPL"),
                     broker=broker), seen_before())

    assert (saved_signals(bot_conn), broker.sells()) == ([("seller", "sell", "AAPL", True, 10, None, 1, 0)],
                                                         [("AAPL", 10)])

def test_sell_goes_out_when_the_latest_price_answer_is_unreadable(bot_conn):
    """Review and send a sell when Alpaca's latest-price answer can't be read: only the buys lose their price"""
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="shadow")
    data_client = FakeDataClient("AAPL", "MSFT", prices={"MSFT": 3.0}, traded_at=None)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller(), "buyer": Buyer()}, data_client=data_client,
                     broker=broker, watchlist=("AAPL", "MSFT")), seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_sell_goes_out_when_building_the_order_facts_hits_a_bug(bot_conn, monkeypatch):
    """Send the sells through the no-snapshot path when building the facts raises a bug, and alert it once"""
    def broken_facts(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.review.build_order_facts", broken_facts)
    sample = held_by_seller(bot_conn)
    broker, notes = TradingBroker(sample["orders"], positions={"AAPL": 10}), Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     notes=notes), seen_before())

    assert broker.sells() == [("AAPL", 10)]
    assert [message[:44] for _, message in notes.sent] == ["Order facts unavailable: building them faile"]

def test_sell_whose_answer_cannot_be_saved_spends_the_tickers_count(bot_conn):
    """Send no second sell of a ticker this cycle once a sent sell's answer couldn't be saved: the count wasn't
    lowered, so another sell could go short"""
    broker = TradingBroker(two_positions(bot_conn), positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn, ANSWER_SQL, ANSWER_DENIED),
                     {"seller": Seller()}, data_client=priced("AAPL"), broker=broker), seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_exit_sell_whose_answer_cannot_be_saved_spends_the_tickers_count(bot_conn):
    """Hand signal sells a spent count for a ticker whose exit sell went out but couldn't be saved"""
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, number=1, opened_at=datetime(2026, 11, 24, 15, 0))
    seller_id = add_strategy(bot_conn, name="seller", mode="live")
    today = bracket_position(bot_conn, seller_id, shares=10, number=2, opened_at=datetime(2026, 11, 25, 15, 0))
    broker = TradingBroker(leftover["orders"] + today["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn, ANSWER_SQL, ANSWER_DENIED),
                     {"seller": Seller()}, data_client=priced("AAPL"), broker=broker), seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_approved_sell_uses_the_snapshots_share_count(bot_conn):
    """Send an approved sell from the count the snapshot read this cycle when Alpaca can't be asked again"""
    sample = held_by_seller(bot_conn)
    broker = OneShareRead(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_signal_sell_whose_order_cannot_be_saved_blocks_this_cycles_buys(bot_conn):
    """Block the rest of this cycle's buys once a sell's order row couldn't be saved, as a failed buy order does"""
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="live")
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn, ANSWER_SQL, ANSWER_DENIED),
                     {"seller": Seller(), "buyer": Buyer()}, data_client=priced("AAPL", "MSFT"), broker=broker,
                     watchlist=("AAPL", "MSFT")), seen_before())

    assert (broker.sells(), broker.buys()) == ([("AAPL", 10)], [])

def test_exit_sell_whose_order_cannot_be_saved_blocks_this_cycles_buys(bot_conn):
    """Block this cycle's buys when the exit sweep stopped on a database error; later cycles decide for themselves"""
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, number=1, opened_at=datetime(2026, 11, 24, 15, 0))
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, state = TradingBroker(leftover["orders"], positions={"AAPL": 10}), seen_before()

    run_cycle(inputs(CycleConnection(bot_conn, ANSWER_SQL, ANSWER_DENIED),
                     {"buyer": Buyer()}, data_client=priced("MSFT"), broker=broker, watchlist=("MSFT",)), state)

    assert (broker.sells(), broker.buys(), state.failed_writes) == ([("AAPL", 10)], [], set())

def test_signal_sell_leaves_another_strategys_position_in_the_same_ticker_alone(bot_conn):
    """Sell only the signalling strategy's shares when another strategy holds the same ticker"""
    seller_id = add_strategy(bot_conn, name="seller", mode="live")
    own = bracket_position(bot_conn, seller_id, shares=10, number=1, opened_at=datetime(2026, 11, 25, 15, 0))
    other_id = add_strategy(bot_conn, name="other", mode="live")
    theirs = bracket_position(bot_conn, other_id, shares=10, number=2, opened_at=datetime(2026, 11, 25, 15, 1))
    broker = TradingBroker(own["orders"] + theirs["orders"], positions={"AAPL": 20})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    sold = bot_conn.execute("SELECT DISTINCT strategy_id FROM orders WHERE side = 'sell' AND exit_reason = 'signal'"
                            ).fetchall()
    assert (broker.sells(), [row.strategy_id for row in sold]) == ([("AAPL", 10)], [seller_id])

def test_shadow_sell_with_a_snapshot_is_saved_skipped_and_not_sent(bot_conn):
    """Save a shadow strategy's sell skipped as shadow with its risk decision, and never send it"""
    sample = held_by_seller(bot_conn, mode="shadow")
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert (saved_signals(bot_conn), broker.sells()) == ([("seller", "sell", "AAPL", False, 0, "shadow", 1, 0)], [])

def test_signal_sell_reads_its_own_share_count_when_the_exit_step_failed(bot_conn, monkeypatch):
    """Still send a signal sell when the exit step hit a bug and returned no count"""
    def broken_exits(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle.run_exits", broken_exits)
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_rejected_sell_does_not_stop_the_strategys_other_positions(bot_conn):
    """Still try the strategy's next position when Alpaca rejects the sell of the first"""
    broker = TradingBroker(two_positions(bot_conn), positions={"AAPL": 20},
                           sell_error=OrderRejected("insufficient qty"))

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert broker.sells() == [("AAPL", 10), ("AAPL", 10)]

def test_sell_without_a_snapshot_with_a_bad_entry_price_still_closes_the_position(bot_conn):
    """Send a no-snapshot sell whose entry price is NaN, saved at the position's entry price"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10}, account_error=True)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": BadPriceSeller()}, data_client=priced("AAPL"),
                     broker=broker), seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_sell_whose_close_hits_a_bug_after_sending_spends_the_tickers_count(bot_conn, monkeypatch):
    """Send no other strategy's sell of a ticker once a close raised after its sell went out uncounted"""
    import exits.close
    real, calls = exits.close.place_order, []

    def sends_then_raises(*args, **kwargs):
        calls.append(1)
        result = real(*args, **kwargs)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return result

    monkeypatch.setattr("exits.close.place_order", sends_then_raises)
    orders = []
    for number, name in ((1, "other"), (2, "seller")):
        strategy_id = add_strategy(bot_conn, name=name, mode="live")
        orders += bracket_position(bot_conn, strategy_id, shares=10, number=number,
                                   opened_at=datetime(2026, 11, 25, 15, number))["orders"]
    broker = TradingBroker(orders, positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"other": OtherSeller(), "seller": Seller()},
                     data_client=priced("AAPL"), broker=broker), seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_signal_sell_reads_a_fresh_share_count_rather_than_the_snapshots(bot_conn):
    """Sell what Alpaca holds now (4), not the snapshot's older count (10), when the sweep didn't read it"""
    sample = held_by_seller(bot_conn)
    broker = SoldByHand(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert broker.sells() == [("AAPL", 4)]

def test_sell_without_a_snapshot_or_share_counts_is_retried_by_the_next_sweep(bot_conn):
    """Hand a no-snapshot sell that couldn't get a count to the exit sweep, so it still goes out (as a signal sell)
    once Alpaca answers, even though its candle is done"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], account_error=True, positions_error=BrokerUnavailable("timed out"))
    state = seen_before()
    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              state)
    broker.positions_error, broker.positions = None, {"AAPL": 10}

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     now=at("10:16:30")), state)

    assert (broker.sells(), [row[1] for row in sell_rows(bot_conn)]) == ([("AAPL", 10)], ["signal"])

def test_sell_whose_review_hits_a_bug_still_goes_out(bot_conn, monkeypatch):
    """Send a sell whose review raised through the no-snapshot path, and say so in its one alert"""
    def broken_review(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.review.review_order", broken_review)
    sample = held_by_seller(bot_conn)
    broker, notes = TradingBroker(sample["orders"], positions={"AAPL": 10}), Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     notes=notes), seen_before())

    assert (broker.sells(), saved_signals(bot_conn)) == ([("AAPL", 10)], [("seller", "sell", "AAPL", True, 10, None,
                                                                          0, 0)])
    assert notes.sent == [("critical", "Couldn't review seller sell AAPL: RuntimeError: boom. The other signals still "
                                       "go through; this sell goes out without the review.")]

def test_sell_whose_order_step_hits_a_bug_is_not_sent_twice(bot_conn, monkeypatch):
    """Send no second sell through the no-snapshot path when the bug came after the sell reached its order step"""
    import exits.close
    real = exits.close.place_order

    def sends_then_raises(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("boom")

    monkeypatch.setattr("exits.close.place_order", sends_then_raises)
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert (broker.sells(), len(saved_signals(bot_conn))) == ([("AAPL", 10)], 1)

def test_sell_after_the_close_whose_signal_cannot_be_saved_still_alerts(bot_conn):
    """Alert a reviewed sell skipped because the market closed even when its signal couldn't be saved"""
    sample = held_by_seller(bot_conn)
    broker, notes = TradingBroker(sample["orders"], positions={"AAPL": 10}), Notes()

    run_cycle(inputs(CycleConnection(bot_conn, "INSERT INTO signals", SIGNALS_DENIED), {"seller": Seller()},
                     data_client=priced("AAPL"), broker=broker, notes=notes, now=at("16:00:30")), seen_before())

    assert ("critical", "Sell of AAPL for seller skipped: the market is closed. If it's a day position it stays "
                        "open overnight with only its bracket stop; check the account.") in notes.sent

def test_no_snapshot_sell_that_hits_a_bug_alerts_once_and_recovers_once(bot_conn, monkeypatch):
    """Alert a no-snapshot sell's bug once over two ticks, still send the other strategy's sell, and alert once when
    it works again"""
    import engine.orders
    real, broken = engine.orders.close_position, {"seller"}

    def fails_for_seller(position, *args, **kwargs):
        if position["strategy"] in broken:
            raise RuntimeError("boom")
        return real(position, *args, **kwargs)

    monkeypatch.setattr("engine.orders.close_position", fails_for_seller)
    orders = []
    for number, (name, ticker) in enumerate((("other", "MSFT"), ("seller", "AAPL")), start=1):
        strategy_id = add_strategy(bot_conn, name=name, mode="live")
        orders += bracket_position(bot_conn, strategy_id, ticker=ticker, shares=10, number=number,
                                   opened_at=datetime(2026, 11, 25, 15, number))["orders"]
    broker = TradingBroker(orders, positions={"AAPL": 10, "MSFT": 10}, account_error=True)
    notes, state = Notes(), seen_before()
    strategies = {"other": OtherSeller(), "seller": Seller()}

    for time in ("10:15:30", "10:30:30"):
        run_cycle(inputs(CycleConnection(bot_conn), strategies, data_client=priced("AAPL", "MSFT"), broker=broker,
                         notes=notes, watchlist=(), now=at(time)), state)
    broken.clear()
    run_cycle(inputs(CycleConnection(bot_conn), strategies, data_client=priced("AAPL", "MSFT"), broker=broker,
                     notes=notes, watchlist=(), now=at("10:45:30")), state)

    sells = [message[:31] for _, message in notes.sent if "sell seller AAPL" in message]
    assert sells == ["Cycle step sell seller AAPL fai", "Cycle step sell seller AAPL wor"]
    assert ("MSFT", 10) in broker.sells()

def test_sweep_retry_of_a_rejected_signal_sell_keeps_its_signal(bot_conn):
    """Save the sweep's retry of a rejected signal sell with the same signal_id, so the sell that goes out can be
    joined to the signal that asked for it"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10}, sell_error=OrderRejected("halted"))
    state = seen_before()
    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              state)
    broker.sell_error = None

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     now=at("10:16:30")), state)

    [(first, _, _), (retry, reason, _)] = sell_rows(bot_conn)
    assert (retry, reason) == (first, "signal") and first is not None

def test_sweep_retry_of_a_signal_sell_keeps_its_signal_after_a_restart(bot_conn):
    """Find a rejected signal sell's signal_id from its saved order when the exit watch was lost to a restart"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10}, sell_error=OrderRejected("halted"))
    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())
    broker.sell_error = None

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     now=at("10:16:30")), CycleState())

    [(first, _, _), (retry, reason, _)] = sell_rows(bot_conn)
    assert (retry, reason) == (first, "signal") and first is not None

@pytest.mark.parametrize("snapshot", [True, False])
def test_sell_lost_to_a_dropped_connection_runs_its_candle_again(bot_conn, monkeypatch, snapshot):
    """Run a sell's candle again when the connection dropped before the sell went out: a rerun can't send a sell
    twice, so a sell's candle is never remembered early (with or without a snapshot)"""
    import engine.orders
    real, calls = engine.orders.held_positions, []

    def lost_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise LOST
        return real(*args, **kwargs)

    monkeypatch.setattr("engine.orders.held_positions", lost_once)
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}, account_error=not snapshot), seen_before()

    for time in ("10:15:30", "10:15:50"):
        run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                         now=at(time)), state)

    assert broker.sells() == [("AAPL", 10)]

def test_signal_sell_of_a_spent_ticker_keeps_its_exit_orders_and_is_sold_by_the_next_sweep(bot_conn, monkeypatch):
    """Leave a position's stop and target alone when its ticker's count was spent this cycle (a sell went out and
    was never counted: not "Alpaca holds none"), and let the next sweep sell it from a fresh count"""
    import exits.close
    real, calls = exits.close.place_order, []

    def sends_then_raises(*args, **kwargs):
        calls.append(1)
        result = real(*args, **kwargs)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return result

    monkeypatch.setattr("exits.close.place_order", sends_then_raises)
    orders = []
    for number, name in ((1, "other"), (2, "seller")):
        strategy_id = add_strategy(bot_conn, name=name, mode="live")
        orders.append(bracket_position(bot_conn, strategy_id, shares=10, number=number,
                                       opened_at=datetime(2026, 11, 25, 15, number))["orders"])
    broker, state = TradingBroker(orders[0] + orders[1], positions={"AAPL": 20}), seen_before()
    strategies = {"other": OtherSeller(), "seller": Seller()}
    run_cycle(inputs(CycleConnection(bot_conn), strategies, data_client=priced("AAPL"), broker=broker), state)
    untouched = not {order.alpaca_order_id for order in orders[1]} & cancelled(broker)

    run_cycle(inputs(CycleConnection(bot_conn), strategies, data_client=priced("AAPL"), broker=broker,
                     now=at("10:16:30")), state)

    assert (untouched, broker.sells()) == (True, [("AAPL", 10), ("AAPL", 10)])

def test_sell_without_a_snapshot_of_a_spent_ticker_is_handed_to_the_next_sweep(bot_conn):
    """Hand a no-snapshot sell to the sweep when the sweep spent its ticker's count this cycle, instead of saving it
    as nothing to sell; the next sweep sells it"""
    every, _ = two_holders(bot_conn)
    broker, state = TradingBroker(every, positions={"AAPL": 20}, account_error=True), seen_before()
    run_cycle(inputs(CycleConnection(bot_conn, ANSWER_SQL, ANSWER_DENIED), {"seller": Seller()},
                     data_client=priced("AAPL"), broker=broker), state)
    first = saved_signals(bot_conn)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     now=at("10:16:30")), state)

    assert (first, broker.sells()) == ([], [("AAPL", 10), ("AAPL", 10)])

def test_signal_sell_whose_close_hits_a_bug_is_handed_to_the_next_sweep_with_its_signal(bot_conn, monkeypatch):
    """Hand an approved sell whose close raised before anything went out to the sweep, which sells it next cycle
    with the signal's id"""
    import engine.orders
    real, calls = engine.orders.close_position, []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr("engine.orders.close_position", fails_once)
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              state)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     now=at("10:16:30")), state)

    [(signal_id, reason, _)] = sell_rows(bot_conn)
    assert (broker.sells(), reason, signal_id is not None) == ([("AAPL", 10)], "signal", True)

def test_fallback_sell_whose_order_cannot_be_saved_blocks_this_cycles_buys(bot_conn, monkeypatch):
    """Block the rest of the cycle's buys when a sell sent without its review couldn't save its order, as the
    reviewed path does"""
    import engine.review
    real = engine.review.review_order

    def sells_break(request, *args, **kwargs):
        if request.signal.side == "sell":
            raise RuntimeError("boom")
        return real(request, *args, **kwargs)

    monkeypatch.setattr("engine.review.review_order", sells_break)
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="live")
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn, ANSWER_SQL, ANSWER_DENIED), {"seller": Seller(), "buyer": Buyer()},
                     data_client=priced("AAPL", "MSFT"), broker=broker, watchlist=("AAPL", "MSFT")), seen_before())

    assert (broker.sells(), broker.buys()) == ([("AAPL", 10)], [])

def fails_for(monkeypatch, names: set):
    """Make the engine's close_position raise for the strategies in names (before anything is touched or sent)"""
    import engine.orders
    real = engine.orders.close_position

    def close(position, *args, **kwargs):
        if position["strategy"] in names:
            raise RuntimeError("boom")
        return real(position, *args, **kwargs)

    monkeypatch.setattr("engine.orders.close_position", close)

def test_close_that_fails_before_sending_leaves_another_strategys_sell_in_the_ticker_going(bot_conn, monkeypatch):
    """Still send another strategy's sell of the same ticker when one close keeps failing before anything went out:
    the count is still right, so one bad position never holds the others"""
    fails_for(monkeypatch, {"other"})
    orders = []
    for number, name in ((1, "other"), (2, "seller")):
        strategy_id = add_strategy(bot_conn, name=name, mode="live")
        orders += bracket_position(bot_conn, strategy_id, shares=10, number=number,
                                   opened_at=datetime(2026, 11, 25, 15, number))["orders"]
    broker = TradingBroker(orders, positions={"AAPL": 20})

    run_cycle(inputs(CycleConnection(bot_conn), {"other": OtherSeller(), "seller": Seller()},
                     data_client=priced("AAPL"), broker=broker), seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_strategys_other_positions_still_close_and_the_failed_one_goes_to_the_sweep_with_its_signal(bot_conn,
                                                                                                   monkeypatch):
    """Close a strategy's other positions in the ticker when its first close raised before sending, hand that one to
    the next sweep with the signal's id, and count one error"""
    import engine.orders
    real, calls = engine.orders.close_position, []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr("engine.orders.close_position", fails_once)
    broker, state = TradingBroker(two_positions(bot_conn), positions={"AAPL": 20}), seen_before()
    report = run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"),
                              broker=broker), state)
    first_tick = broker.sells()

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     now=at("10:16:30")), state)

    signals = {row[0] for row in sell_rows(bot_conn)}
    assert (first_tick, broker.sells(), report.errors) == ([("AAPL", 10)], [("AAPL", 10), ("AAPL", 10)], 1)
    assert len(signals) == 1 and None not in signals

def test_sell_whose_order_step_fails_blocks_this_cycles_buys_and_says_the_sweep_retries(bot_conn, monkeypatch):
    """Block the rest of the cycle's buys when a sell's order step raised (an order may be out), and say the sweep
    retries it"""
    fails_for(monkeypatch, {"seller"})
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, notes = TradingBroker(sample["orders"], positions={"AAPL": 10}), Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller(), "buyer": Buyer()},
                     data_client=priced("AAPL", "MSFT"), broker=broker, notes=notes, watchlist=("AAPL", "MSFT")),
              seen_before())

    assert broker.buys() == []
    assert ("critical", "Couldn't review seller sell AAPL: RuntimeError: boom. The other signals still go through; "
                        "the exit sweep retries it.") in notes.sent

class DeniedOnce(CycleConnection):
    """CycleConnection whose first statement starting with sql fails with a data error (not a lost connection)"""

    def __init__(self, conn, sql):
        super().__init__(conn, sql, pyodbc.ProgrammingError("42000", "The SELECT permission was denied"))
        self.seen = 0

    def _check(self, sql):
        if sql.lstrip().startswith(self.sql):
            self.seen += 1
            if self.seen == 1:
                raise self.error

def test_sell_whose_first_read_fails_is_handed_to_the_next_sweep(bot_conn):
    """Hand a sell to the sweep when its close failed on the database before its close was started"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    run_cycle(inputs(DeniedOnce(bot_conn, "SELECT order_id, client_order_id, alpaca_order_id, side, order_type"),
                     {"seller": Seller()}, data_client=priced("AAPL"), broker=broker), state)
    first_tick = broker.sells()

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     now=at("10:16:30")), state)

    assert (first_tick, broker.sells()) == ([], [("AAPL", 10)])

def test_no_snapshot_sell_failure_closes_once_the_reviewed_sell_works(bot_conn, monkeypatch):
    """Close a sell's no-snapshot failure (with one recovery alert) once the same strategy's reviewed sell of the
    ticker works again, so its next failure alerts again"""
    import engine.orders
    real, broken = engine.orders.close_position, [True]

    def close(*args, **kwargs):
        if broken[0]:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr("engine.orders.close_position", close)
    sample = held_by_seller(bot_conn)
    broker, notes, state = TradingBroker(sample["orders"], positions={"AAPL": 10}, account_error=True), Notes(), \
        seen_before()
    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     notes=notes), state)
    broker.account_error, broken[0] = False, False

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     notes=notes, now=at("10:30:30")), state)

    assert ("critical", "seller AAPL signals are reviewed again.") in notes.sent

def test_exit_close_that_hits_a_bug_is_counted_in_the_report(bot_conn, monkeypatch):
    """Count a sweep close that hit a bug as one error in the cycle's report"""
    def broken_close(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("exits.sweep.close_position", broken_close)
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, opened_at=datetime(2026, 11, 24, 15, 0))

    report = run_cycle(inputs(CycleConnection(bot_conn), {}, broker=TradingBroker(leftover["orders"])),
                       seen_before())

    assert report.errors == 1

def test_exit_sweep_sells_from_the_snapshots_count_when_alpaca_cannot_answer_again(bot_conn):
    """Let the sweep sell from the count the snapshot read this cycle when Alpaca can't be asked again, as signal
    sells do: one share count for every sell in the cycle"""
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, opened_at=datetime(2026, 11, 24, 15, 0))
    broker = OneShareRead(leftover["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {}, broker=broker), seen_before())

    assert broker.sells() == [("AAPL", 10)]

def test_sweep_that_cannot_read_positions_counts_an_error_and_alerts_critical_once_then_recovers(bot_conn,
                                                                                                monkeypatch):
    """Count a sweep that couldn't read positions as one error, alert critical once mid-day (closes already started
    wait on it), and once when it reads again"""
    reads = iter([READ_DENIED, READ_DENIED, None])

    def positions(conn, holding_types):
        error = next(reads)
        if error is not None:
            raise error
        return []

    monkeypatch.setattr("exits.sweep.get_positions_by_holding_type", positions)
    notes, state = Notes(), seen_before()

    reports = [run_cycle(inputs(CycleConnection(bot_conn), {}, notes=notes, now=at(time)), state)
               for time in ("10:15:30", "10:16:30", "10:17:30")]

    sweep = [(kind, message) for kind, message in notes.sent if "xit sweep" in message]
    assert [report.errors for report in reports] == [1, 1, 0]
    assert sweep == [("critical", "The exit sweep can't read open positions: the database didn't answer. Positions "
                                  "whose close started, and day positions at the close, wait; the bot retries every "
                                  "cycle."),
                     ("critical", "The exit sweep reads open positions again.")]

def test_selling_from_the_snapshots_count_alerts_health(bot_conn):
    """Alert health when a signal sell is counted from the risk snapshot's share count because Alpaca can't answer"""
    sample = held_by_seller(bot_conn)
    notes = Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), notes=notes,
                     broker=OneShareRead(sample["orders"], positions={"AAPL": 10})), seen_before())

    assert [kind for kind, message in notes.sent if message.startswith("Alpaca didn't give share counts")] == ["health"]

def test_no_share_count_at_all_alerts_critical(bot_conn):
    """Alert critical when a sell finds no share count at all: no snapshot and Alpaca can't answer"""
    sample = held_by_seller(bot_conn)
    notes = Notes()

    class NoCounts(TradingBroker):
        def get_positions(self):
            raise BrokerUnavailable("No answer from Alpaca: read timed out")

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), notes=notes,
                     broker=NoCounts(sample["orders"], positions={"AAPL": 10})), seen_before())

    assert [kind for kind, message in notes.sent if message.startswith("No share counts")] == ["critical"]

def test_snapshot_count_recovers_in_a_cycle_with_no_sell(bot_conn):
    """Check Alpaca's counts in a cycle that needed none while a count failure is open, so the recovery doesn't wait
    for the next sell"""
    sample = held_by_seller(bot_conn)
    notes, state = Notes(), seen_before()
    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), notes=notes,
                     broker=OneShareRead(sample["orders"], positions={"AAPL": 10})), state)

    run_cycle(inputs(CycleConnection(bot_conn), {}, notes=notes, now=at("10:16:30"),
                     broker=TradingBroker(sample["orders"], positions={"AAPL": 10})), state)

    counts = [(kind, message) for kind, message in notes.sent if "share counts" in message]
    assert counts == [("health", "Alpaca didn't give share counts (BrokerUnavailable: No answer from Alpaca: read timed "
                                 "out); sells are counted from the risk snapshot's, read earlier this cycle, until it "
                                 "does."),
                      ("health", "Alpaca's share counts are back; sells are counted from them again.")]

def test_count_failure_still_going_is_not_alerted_again(bot_conn):
    """Send nothing more in a later cycle whose check still can't get Alpaca's counts"""
    sample = held_by_seller(bot_conn)
    notes, state = Notes(), seen_before()
    broker = OneShareRead(sample["orders"], positions={"AAPL": 10})
    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), notes=notes,
                     broker=broker), state)

    run_cycle(inputs(CycleConnection(bot_conn), {}, notes=notes, now=at("10:16:30"),
                     broker=OneShareRead(sample["orders"], positions={"AAPL": 10})), state)

    assert [kind for kind, message in notes.sent if "share counts" in message] == ["health"]

def test_lost_connection_reading_positions_gives_only_the_connection_alert(bot_conn, monkeypatch):
    """Leave a lost connection while the sweep reads positions to the cycle's connection alert, not a second one"""
    def positions(conn, holding_types):
        raise LOST

    monkeypatch.setattr("exits.sweep.get_positions_by_holding_type", positions)
    notes = Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {}, notes=notes), seen_before())

    assert not [message for _, message in notes.sent if "xit sweep" in message]

def test_connection_lost_closing_a_position_counts_one_error(bot_conn, monkeypatch):
    """Count a connection lost while the sweep closes a position once, under the cycle's connection alert, not
    again as the close's own failure"""
    def lost(*args, **kwargs):
        raise LOST

    monkeypatch.setattr("exits.sweep.close_position", lost)
    monkeypatch.setattr("engine.cycle.get_open_positions", lost)
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, opened_at=datetime(2026, 11, 24, 15, 0))
    notes = Notes()

    report = run_cycle(inputs(CycleConnection(bot_conn), {}, broker=TradingBroker(leftover["orders"]),
                              notes=notes), seen_before())

    assert report.errors == 1
    assert [message[:38] for _, message in notes.sent if "connection" in message] == [
        "Lost the database connection mid-cycle"]

def test_close_failing_on_the_database_is_counted_in_the_report(bot_conn, monkeypatch):
    """Count a sweep close that failed on the database as one error in the cycle's report, as a bug is"""
    def denied_close(*args, **kwargs):
        raise READ_DENIED

    monkeypatch.setattr("exits.sweep.close_position", denied_close)
    other_id = add_strategy(bot_conn, name="other", mode="live")
    leftover = bracket_position(bot_conn, other_id, shares=10, opened_at=datetime(2026, 11, 24, 15, 0))

    report = run_cycle(inputs(CycleConnection(bot_conn), {}, broker=TradingBroker(leftover["orders"])),
                       seen_before())

    assert report.errors == 1
