"""
test_engine_ordering.py
Unit tests for the order the cycle reviews buys in, which decides who gets the last account-wide slot
"""

#Third Party Libraries
import pytest

#Local Imports
from engine.candidates import Candidate
from engine.ordering import order_buys
from strategies.signals import Signal

def buy(strategy: str, ticker: str, strategy_id: int = 1) -> Candidate:
    """A day-trade buy of ticker from strategy"""
    signal = Signal(side="buy", time_frame="15Min", holding_type="day", entry_price=10.0, stop_price=9.8,
                    target_price=10.4, reason="test", strategy_version="1.0.0", ticker=ticker, features={})
    return Candidate(strategy=strategy, strategy_id=strategy_id, signal=signal)

def names_and_tickers(candidates: list) -> list:
    """Return (strategy, ticker) per candidate"""
    return [(candidate.strategy, candidate.signal.ticker) for candidate in candidates]

def test_listed_strategies_go_first_in_list_order():
    """Review the strategy listed first before the one listed second, whatever order they arrived in"""
    buys = [buy("breakout", "AAPL"), buy("momentum", "MSFT")]

    ordered = order_buys(buys, rule="strategy_priority", priority=["momentum", "breakout"])

    assert names_and_tickers(ordered) == [("momentum", "MSFT"), ("breakout", "AAPL")]

def test_unlisted_strategies_go_after_listed_ones_by_name():
    """Put strategies missing from the list after every listed one, in name order"""
    buys = [buy("zebra", "AAPL"), buy("alpha", "AAPL"), buy("momentum", "AAPL")]

    ordered = order_buys(buys, rule="strategy_priority", priority=["momentum"])

    assert [candidate.strategy for candidate in ordered] == ["momentum", "alpha", "zebra"]

def test_tickers_within_a_strategy_go_in_ticker_order():
    """Review one strategy's buys by ticker, so the order never depends on how the data came back"""
    buys = [buy("momentum", "TSLA"), buy("momentum", "AAPL"), buy("momentum", "MSFT")]

    ordered = order_buys(buys, rule="strategy_priority", priority=[])

    assert [candidate.signal.ticker for candidate in ordered] == ["AAPL", "MSFT", "TSLA"]

def test_listed_name_with_no_buys_is_ignored():
    """Order the buys normally when the list names a strategy that isn't loaded or has no buys this cycle"""
    buys = [buy("breakout", "AAPL"), buy("momentum", "AAPL")]

    ordered = order_buys(buys, rule="strategy_priority", priority=["retired", "momentum"])

    assert [candidate.strategy for candidate in ordered] == ["momentum", "breakout"]

def test_unknown_rule_raises():
    """Refuse a BUY_ORDER with no sorting rule, naming the rules there are"""
    buys = [buy("momentum", "AAPL")]

    with pytest.raises(ValueError, match=r"Unknown BUY_ORDER 'probability'. Expected one of \['strategy_priority'\]"):
        order_buys(buys, rule="probability", priority=[])
