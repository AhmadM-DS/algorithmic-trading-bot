"""
test_watchlist_builder.py
Unit tests for combining screener hits and popular tickers
"""

#Local Imports
from watchlist.builder import combine

def test_screener_first_then_popular():
    """Put screener hits first, then popular tickers"""
    assert combine(["KTTA", "SOBR"], ["GME", "AMC"], set(), 20) == ["KTTA", "SOBR", "GME", "AMC"]

def test_no_repeats():
    """List each ticker once"""
    assert combine(["GME"], ["GME", "AMC"], set(), 20) == ["GME", "AMC"]

def test_inactive_left_out_everywhere():
    """Leave inactive tickers out of both lists"""
    assert combine(["DEAD", "KTTA"], ["DEAD2", "GME"], {"DEAD", "DEAD2"}, 20) == ["KTTA", "GME"]

def test_cap_keeps_screener_hits():
    """Keep screener hits within the cap"""
    assert combine(["A", "B"], ["C", "D", "E"], set(), 3) == ["A", "B", "C"]

def test_nothing_screened():
    """Use popular tickers when nothing was screened"""
    assert combine([], ["GME"], set(), 20) == ["GME"]

def test_untradable_screener_hit_gives_its_slot_to_a_popular_ticker():
    """Leave out a hit Alpaca can't trade and fill the cap from the popular list instead"""
    assert combine(["ZZZQ", "KTTA"], ["GME", "AMC"], {"ZZZQ"}, 2) == ["KTTA", "GME"]
