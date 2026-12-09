"""
test_data_budget.py
Unit tests for the data API budget (APP-12, 6.6 D4): the busiest minute's data calls from the rows each candle fetch
really returns (whole trading days, extended hours, 1Day's 30Min volume source), the tickers fetched and the cycle
length, and the most watchlist tickers that fit the plan's limit with room for held tickers
"""

#Third Party Libraries
import pytest

#Local Imports
from data import estimate_data_calls, fit_tickers

def test_one_time_frame_is_one_candle_call_plus_one_price_call():
    """Count one page for 15Min x 100 (5 days x 64 bars x 21 tickers = 6,720 rows) and one latest-price request"""
    assert estimate_data_calls({"15Min": 100}, tickers=20, cycle_seconds=60) == 2

def test_intraday_fetch_counts_whole_days_with_extended_hours():
    """Count 5Min x 100 as 3 whole days of 192 bars, 4:00 to 20:00: 21 x 576 = 12,096 rows, 2 pages"""
    assert estimate_data_calls({"5Min": 100}, tickers=20, cycle_seconds=60) == 3

def test_more_rows_than_a_page_cost_more_calls():
    """Count 15Min x 1,000 as 40 days x 64 bars x 21 tickers = 53,760 rows: 6 pages"""
    assert estimate_data_calls({"15Min": 1000}, tickers=20, cycle_seconds=60) == 7

def test_daily_candles_also_fetch_30_minute_bars_for_volume():
    """Count 1Day x 200 as 1 page of daily bars plus 201 days x 32 30Min bars x 21 tickers = 135,072 rows: 14 pages"""
    assert estimate_data_calls({"1Day": 200}, tickers=20, cycle_seconds=60) == 16

def test_each_time_frame_adds_its_calls():
    """Add every time frame's calls: in the busiest minute they're all due at once"""
    assert estimate_data_calls({"15Min": 100, "5Min": 100}, tickers=20, cycle_seconds=60) == 4

@pytest.mark.parametrize("page_rows, calls", [(6720, 2), (6719, 3)])
def test_a_full_page_is_one_call(page_rows, calls):
    """Count exactly one page's rows (21 x 320 = 6,720) as one call and one row more as two"""
    assert estimate_data_calls({"15Min": 100}, tickers=20, cycle_seconds=60, page_rows=page_rows) == calls

@pytest.mark.parametrize("cycle_seconds, calls", [(30, 3), (45, 3)])
def test_shorter_cycles_make_more_price_calls(cycle_seconds, calls):
    """Count every cycle that starts in a minute: two at 30 seconds, and two at 45 (rounded up)"""
    assert estimate_data_calls({"15Min": 100}, tickers=20, cycle_seconds=cycle_seconds) == calls

def test_no_strategies_is_only_the_price_calls():
    """Count only the price calls when no strategy runs"""
    assert estimate_data_calls({}, tickers=20, cycle_seconds=60) == 1

def test_all_tickers_fit_under_a_roomy_limit():
    """Keep every ticker when the estimate is under the limit"""
    assert fit_tickers({"15Min": 100}, max_tickers=20, cycle_seconds=60, limit=180) == 20

def test_tickers_are_cut_to_the_most_that_fit():
    """Cut to the most tickers that fit: 15Min x 1,000 is 2,560 rows each, so 2 pages hold 7 with SPY: 6 tickers"""
    assert fit_tickers({"15Min": 1000}, max_tickers=20, cycle_seconds=60, limit=3) == 6

def test_an_estimate_equal_to_the_limit_fits():
    """Keep the tickers whose calls are exactly the limit"""
    assert fit_tickers({"15Min": 100}, max_tickers=20, cycle_seconds=60, limit=2) == 20

def test_held_tickers_take_room_from_the_watchlist():
    """Leave room for held tickers: one page of 5Min x 100 (576 rows each) holds 16 tickers, or 6 with 10 held"""
    assert (fit_tickers({"5Min": 100}, max_tickers=20, cycle_seconds=60, limit=2),
            fit_tickers({"5Min": 100}, max_tickers=20, cycle_seconds=60, limit=2, held=10)) == (16, 6)

def test_no_tickers_wanted_is_zero():
    """Give 0 when MAX_TICKERS is 0"""
    assert fit_tickers({"15Min": 100}, max_tickers=0, cycle_seconds=60, limit=180) == 0

def test_nothing_fits_when_the_fixed_calls_are_over():
    """Give 0 tickers when even the price calls are over the limit"""
    assert fit_tickers({"15Min": 100}, max_tickers=20, cycle_seconds=10, limit=3) == 0
