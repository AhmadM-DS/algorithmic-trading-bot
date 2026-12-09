"""
test_storage_watchlist.py
Unit tests for the watchlist_screened detail: the run written by screened_detail is the run read_run reads back
(6.6 D2)
"""

#Standard Library
from datetime import date

#Third Party Libraries
import pytest

#Local Imports
from storage.watchlist import read_run, screened_detail

@pytest.mark.parametrize("skipped", ["", "out_of_time 3, yfinance 2"])
def test_the_run_written_is_the_run_read_back(skipped):
    """Read back the run screened_detail wrote, with or without skipped causes"""
    detail = screened_detail(date(2026, 12, 8), 15, 3, "1.0.0", skipped)

    assert read_run(detail) == 15

@pytest.mark.parametrize("detail", ["2026-12-08 run x: 3 hits", "2026-12-08 ran 15: 3 hits", ""])
def test_a_detail_that_isnt_a_run_reads_as_none(detail):
    """Read None from a detail that doesn't name a run"""
    assert read_run(detail) is None
