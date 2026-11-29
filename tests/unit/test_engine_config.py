"""
test_engine_config.py
Unit tests for the engine's settings, so a bad edit fails here instead of in a cycle
"""

#Local Imports
from config.constants import BUY_ORDER, STRATEGY_PRIORITY
from engine.ordering import BUY_ORDERS

def test_buy_order_is_a_known_rule():
    """Keep BUY_ORDER to a rule order_buys can sort by"""

    assert BUY_ORDER in BUY_ORDERS

def test_strategy_priority_names_each_strategy_once():
    """Refuse a priority list that names a strategy twice, which would make its rank ambiguous"""

    assert len(STRATEGY_PRIORITY) == len(set(STRATEGY_PRIORITY))
