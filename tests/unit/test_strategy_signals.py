"""
test_strategy_signals.py
Unit tests for the Signal checks that stop a bad strategy result before it reaches the database
"""

#Third Party Libraries
import pytest

#Local Imports
from strategies.signals import Signal

VALID = {"side": "buy", "time_frame": "15Min", "holding_type": "day", "entry_price": 10.0, "stop_price": 9.8,
         "target_price": 10.4, "reason": "test", "strategy_version": "1.0.0", "ticker": "AAPL", "features": {}}
"""A valid day-trade buy; each test changes one value"""

def test_side_other_than_buy_or_sell_is_rejected():
    """Reject a side the signals table can't hold"""
    values = {**VALID, "side": "hold"}

    with pytest.raises(ValueError, match="Unknown side 'hold'"):
        Signal(**values)

@pytest.mark.parametrize("field", ["entry_price", "stop_price", "target_price"])
@pytest.mark.parametrize("price", [float("nan"), float("inf"), 0, -1.0])
def test_price_that_is_not_a_positive_number_is_rejected(field, price):
    """Reject a NaN, infinite, zero or negative price before it reaches a DECIMAL column"""
    values = {**VALID, field: price}

    with pytest.raises(ValueError, match=f"{field} {price!r} isn't valid"):
        Signal(**values)

@pytest.mark.parametrize("field, column_size", [("ticker", 10), ("reason", 256), ("strategy_version", 20)])
def test_text_longer_than_its_column_is_rejected(field, column_size):
    """Reject text one character longer than its signals / tickers column, instead of cutting it"""
    values = {**VALID, field: "A" * (column_size + 1)}

    with pytest.raises(ValueError, match=f"{field} is {column_size + 1} characters"):
        Signal(**values)

def test_text_exactly_as_long_as_its_column_is_accepted():
    """Accept a ticker, reason and version that fill their columns exactly"""
    values = {**VALID, "ticker": "A" * 10, "reason": "A" * 256, "strategy_version": "A" * 20}

    signal = Signal(**values)

    assert (len(signal.ticker), len(signal.reason), len(signal.strategy_version)) == (10, 256, 20)

def test_sell_without_stop_or_target_is_accepted():
    """Allow a sell with no stop or target, since it closes a position"""
    values = {**VALID, "side": "sell", "stop_price": None, "target_price": None}

    signal = Signal(**values)

    assert signal.stop_price is None and signal.target_price is None

@pytest.mark.parametrize("price", [float("nan"), float("inf"), 0, -1.0, None])
def test_sell_with_no_usable_entry_price_is_kept_without_one(price):
    """Keep a sell whose entry price is missing or bad, with no price: a sell needs none and is never lost"""
    values = {**VALID, "side": "sell", "stop_price": None, "target_price": None, "entry_price": price}

    signal = Signal(**values)

    assert signal.entry_price is None

def test_sell_reason_longer_than_its_column_is_cut_to_fit():
    """Cut a sell's reason to its column instead of raising: a sell is never lost to a long text"""
    values = {**VALID, "side": "sell", "stop_price": None, "target_price": None, "reason": "A" * 300}

    signal = Signal(**values)

    assert signal.reason == "A" * 256
