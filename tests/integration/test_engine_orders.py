"""
test_engine_orders.py
Integration tests for the sells that go out without a risk snapshot (D10): where the market hours start and end,
what Alpaca's count allows, and how often Alpaca is asked
"""

#Standard Library
from datetime import datetime

#Third Party Libraries
import pytest

#Local Imports
from config.constants import MARKET_DATA_PLAN
from cycle_samples import criticals
from engine.candidates import Candidate
from engine.orders import sell_without_snapshot
from engine.saving import SignalStamp
from engine_samples import CALENDAR, Seller, TradingBroker, ny
from execution.broker import BrokerUnavailable
from exit_samples import CommitCounter, bracket_position
from exits import ExitWatch, ShareBook
from risk_samples import add_strategy

@pytest.fixture
def conn(bot_conn):
    """The bot connection, with commits counted instead of made"""
    return CommitCounter(bot_conn)

HOLIDAY_WEEK = {**CALENDAR, ny("2026-11-27 09:30").date(): {"open": ny("2026-11-27 09:30"),
                                                             "close": ny("2026-11-27 13:00")}}
"""CALENDAR plus Thanksgiving (Thursday Nov 26, closed, so not in it) and Black Friday (Nov 27, closes at 13:00)"""

def held(conn, name="seller", number=1) -> tuple:
    """A live strategy holding 10 AAPL since yesterday; returns (the Candidate selling it, its broker orders)"""
    strategy_id = add_strategy(conn, name=name, mode="live")
    sample = bracket_position(conn, strategy_id, shares=10, number=number, opened_at=datetime(2026, 11, 24, 15, 0))
    signal = Seller().make_signal(ticker="AAPL", side="sell", reason="test", entry_price=3.0, features={})
    return Candidate(name, strategy_id, signal), sample["orders"]

def sell(conn, candidate, broker, now, *, mode="live", book=None, calendar=CALENDAR):
    """Run one no-snapshot sell at now (New York text) and return its signal_id"""
    moment = ny(now).to_pydatetime()
    stamp = SignalStamp(generated_at=moment, git_commit="a" * 40, market_data_plan=MARKET_DATA_PLAN, data_feed="sip")
    return sell_without_snapshot(conn, candidate, mode=mode, broker=broker, book=book or ShareBook(broker),
                                 now=moment, calendar=calendar, stamp=stamp, exit_watch=ExitWatch(),
                                 failed_writes=set(), alert=[].append)

def saved(conn) -> list:
    """(taken, quantity, primary skip code) of every saved signal"""
    rows = conn.execute("SELECT s.taken, s.quantity, r.code FROM signals s LEFT JOIN skip_reasons r "
                        "ON r.skip_reason_id = s.primary_skip_reason_id ORDER BY s.signal_id").fetchall()
    return [tuple(row) for row in rows]

@pytest.mark.parametrize("now, sent", [("2026-11-25 09:30", True), ("2026-11-25 15:59:59", True),
                                       ("2026-11-25 16:00", False), ("2026-11-25 09:29:59", False),
                                       ("2026-11-21 12:00", False)])
def test_sell_goes_out_only_in_regular_hours(conn, now, sent):
    """Send from the open up to (not at) the close; at the close, before the open or on a weekend it's saved
    skipped as market_closed"""
    candidate, orders = held(conn)
    broker = TradingBroker(orders, positions={"AAPL": 10})

    sell(conn, candidate, broker, now)

    expected = [(True, 10, None)] if sent else [(False, 0, "market_closed")]
    assert (saved(conn), bool(broker.sells())) == (expected, sent)

@pytest.mark.parametrize("now, sent", [("2026-11-27 12:59:59", True), ("2026-11-27 13:00", False),
                                       ("2026-11-27 14:00", False), ("2026-11-26 12:00", False)])
def test_sell_follows_a_half_days_close_and_a_holiday(conn, now, sent):
    """Send up to a half day's early close and not after it; on a holiday it's saved skipped as market_closed"""
    candidate, orders = held(conn)
    broker = TradingBroker(orders, positions={"AAPL": 10})

    sell(conn, candidate, broker, now, calendar=HOLIDAY_WEEK)

    expected = [(True, 10, None)] if sent else [(False, 0, "market_closed")]
    assert (saved(conn), bool(broker.sells())) == (expected, sent)

def test_sell_of_a_ticker_alpaca_shows_short_is_saved_skipped(conn):
    """Treat a negative count at Alpaca (a short) as nothing to sell: saved skipped, never sent"""
    candidate, orders = held(conn)
    broker = TradingBroker(orders, positions={"AAPL": -5})

    sell(conn, candidate, broker, "2026-11-25 11:00")

    assert (saved(conn), broker.sells()) == ([(False, 0, "nothing_to_sell")], [])

def test_alpaca_is_asked_for_share_counts_once_per_cycle(conn):
    """Ask Alpaca once when it can't answer, not once per sell"""
    first, orders = held(conn)
    second, more = held(conn, name="other", number=2)
    broker = TradingBroker(orders + more, positions_error=BrokerUnavailable("timed out"))
    book = ShareBook(broker)

    for candidate in (first, second):
        sell(conn, candidate, broker, "2026-11-25 11:00", book=book)

    assert broker.calls.count(("positions",)) == 1

def test_shadow_sell_after_the_close_is_decided_as_a_reviewed_one(conn):
    """Save a shadow strategy's sell after the close with both reasons (shadow first) and alert the closed market,
    as the reviewed path does, without asking Alpaca"""
    candidate, orders = held(conn)
    broker, sent = TradingBroker(orders, positions={"AAPL": 10}), []
    moment = ny("2026-11-25 16:30").to_pydatetime()
    stamp = SignalStamp(generated_at=moment, git_commit="a" * 40, market_data_plan=MARKET_DATA_PLAN, data_feed="sip")

    sell_without_snapshot(conn, candidate, mode="shadow", broker=broker, book=ShareBook(broker), now=moment,
                          calendar=CALENDAR, stamp=stamp, exit_watch=ExitWatch(), failed_writes=set(),
                          alert=sent.append)

    codes = conn.execute("SELECT r.code FROM signal_skip_reasons s JOIN skip_reasons r "
                         "ON r.skip_reason_id = s.skip_reason_id").fetchall()
    assert (saved(conn), {row.code for row in codes}) == ([(False, 0, "shadow")], {"shadow", "market_closed"})
    assert (len(sent), broker.calls) == (1, [])

def test_sell_of_a_strategy_with_no_known_mode_is_not_held_back(conn):
    """Send a sell whose strategy's mode isn't known: only a shadow strategy's sell is held back"""
    candidate, orders = held(conn)
    broker = TradingBroker(orders, positions={"AAPL": 10})

    sell(conn, candidate, broker, "2026-11-25 11:00", mode=None)

    assert broker.sells() == [("AAPL", 10)]
