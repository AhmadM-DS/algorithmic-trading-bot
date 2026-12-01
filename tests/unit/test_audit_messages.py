"""
test_audit_messages.py
Unit tests for the end-of-day audit's Discord text: numbers, problem keys, the result line and unknown kinds
"""

#Standard Library
from datetime import date

#Third Party Libraries
import pytest

#Local Imports
from audit.matching import Failure
from audit.messages import key_line, problem_list, result_line

DAY = date(2026, 11, 2)
COUNTS = {"fills_at_alpaca": 2, "fills_in_db": 2, "catch_up_fills": 0, "audit_fills": 0}

def test_numbers_drop_trailing_zeros_and_keep_cents():
    """Show 10.500 shares as 10.5, a price of 5 as 5.00 and keep a price's extra places"""
    failures = [Failure("share_mismatch", "AAPL", None, {"alpaca": "10.500", "database": "0"}),
                Failure("price_mismatch", "AAPL", "f1", {"alpaca": {"price": "5"}, "database": {"price": "5.123"}})]

    text = problem_list(DAY, failures)

    assert text == ("Audit of 2026-11-02 problems:\n• share_mismatch on AAPL: Alpaca 10.5 shares, database 0\n"
                    "• price_mismatch on AAPL fill f1: Alpaca 5.00, database 5.123")

def test_keys_name_an_activity_id_and_leave_out_a_missing_ticker():
    """Call an unreadable activity's ID an id, and name cash with no ticker"""

    assert (key_line(("unreadable_activity", None, "a-1")), key_line(("cash", None, None))) == (
        "unreadable_activity id a-1", "cash")

def test_bad_open_time_is_flagged_not_raised():
    """Show an open-position problem without its numbers when its open time can't be read"""
    failure = Failure("eod_position_open", "AAPL", None,
                      {"holding_type": "day", "position_id": 1, "quantity": "10", "opened_at": "yesterday"})

    assert problem_list(DAY, [failure]).endswith("• eod_position_open on AAPL (its numbers couldn't be read)")

def test_kind_with_no_message_format_is_a_bug_not_bad_data():
    """Raise for a failure kind the messages don't know, instead of blaming its details"""

    with pytest.raises(NotImplementedError, match="new_kind"):
        problem_list(DAY, [Failure("new_kind", "AAPL", None, {})])

def test_one_fill_with_two_problems_counts_once_and_every_blocked_ticker_is_named():
    """Count a fill with a price and a quantity problem as one unmatched fill, and name each blocked ticker"""
    failures = [Failure("price_mismatch", "AAPL", "f1"), Failure("quantity_mismatch", "AAPL", "f1"),
                Failure("eod_position_open", "MSFT")]

    line = result_line(DAY, failures, COUNTS, shares_checked=True, cash_checked=True)

    assert line == ("Audit of 2026-11-02 ❌ stocks: 1 of 2 fills matched (price_mismatch on AAPL, quantity_mismatch on "
                    "AAPL), orders ✅, shares ✅, cash ✅, end-of-day positions closed ❌ (MSFT). Buys of AAPL, MSFT "
                    "blocked; sells still go out.")
