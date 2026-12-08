"""
test_labels_rules.py
Unit tests for the shadow labeler's rules: which buys can never be labeled, the label of one buy, and when one is
given up; pure, so no database or Alpaca
"""

#Standard Library
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

#Third Party Libraries
import pandas as pd
import pytest

#Local Imports
from labels import SimulatedLabel, expired, simulate, skip_reason
from storage.labels import ShadowBuy

BUY = ShadowBuy(signal_id=1, strategy_id=1, strategy="momentum", ticker="AAPL", holding_type="day",
                generated_at=datetime(2026, 12, 1, 15, 15, 7, tzinfo=timezone.utc), stop_price=98.0,
                target_price=104.0, sized_quantity=3)
"""A day buy at 10:15:07 New York with stop 98 and target 104, sized 3 shares"""
CALENDAR = {BUY.generated_at.date(): {"open": pd.Timestamp("2026-12-01 14:30", tz="UTC"),
                                      "close": pd.Timestamp("2026-12-01 21:00", tz="UTC")}}
"""Its day: 9:30 to 16:00 New York"""
STOCKS = {"momentum": "stock"}
AFTER_CLOSE = datetime(2026, 12, 1, 21, 20, tzinfo=timezone.utc)
CLOSE_MINUTES = {"day": 10}
CANDLES = pd.DataFrame({"timestamp": pd.date_range("2026-12-01 15:15", periods=2, freq="1min", tz="UTC"),
                        "open": [100.0, 100.8], "high": [101.0, 104.2], "low": [99.5, 100.5],
                        "close": [100.8, 103.9], "volume": [1000, 1000]})
"""Enters at 100.00, reaches the target in the second minute"""

def check(buy=BUY, asset_classes=STOCKS, calendar=CALENDAR):
    """skip_reason with the default settings"""
    return skip_reason(buy, calendar=calendar, asset_classes=asset_classes, close_minutes=CLOSE_MINUTES)

def run(buy=BUY, candles=CANDLES, asset_classes=STOCKS, calendar=CALENDAR, as_of=AFTER_CLOSE):
    """simulate with a 1-cent cost on 1Min candles"""
    return simulate(buy, candles, calendar=calendar, as_of=as_of, asset_classes=asset_classes,
                    close_minutes=CLOSE_MINUTES, time_frame="1Min", cost_per_share=0.01)

def test_a_day_stock_buy_before_the_close_time_can_be_labeled():
    """Prove the usual buy has no skip reason"""
    assert check() is None

@pytest.mark.parametrize("buy, asset_classes, says", [
    (replace(BUY, holding_type="swing"), STOCKS, "holding type 'swing'"),
    (BUY, {"momentum": "option"}, "Asset class 'option'"),
    (replace(BUY, generated_at=datetime(2026, 12, 1, 20, 52, tzinfo=timezone.utc)), STOCKS, "close time"),
])
def test_buys_that_can_never_be_simulated_are_skipped_with_why(buy, asset_classes, says):
    """Prove a swing buy, an option buy and a buy after the close time each get a skip reason saying why"""
    assert says in check(buy, asset_classes)

def test_a_strategy_not_loaded_or_a_day_not_in_the_calendar_isnt_a_skip():
    """Prove what may change later (a strategy loading again, a calendar reaching that day) is never a skip"""
    assert (check(asset_classes={}), check(calendar={})) == (None, None)

def test_simulate_returns_the_label_and_how_the_trade_ended():
    """Prove the label is (exit - entry - 2 x cost) x the shadow size, with the exit that ended it"""
    assert run() == SimulatedLabel(Decimal("11.9400"), "take_profit")

@pytest.mark.parametrize("changes", [{"asset_classes": {}}, {"calendar": {}},
                                     {"as_of": datetime(2026, 12, 1, 15, 16, tzinfo=timezone.utc)}])
def test_simulate_gives_no_label_yet_while_something_is_missing(changes):
    """Prove a strategy not loaded, a day not in the calendar, or candles not in yet give no label (the buy waits)"""
    assert run(**changes) is None

def test_simulate_raises_on_unreadable_candles():
    """Prove a NaN price raises ValueError, so the labeler counts the buy as failed instead of saving it"""
    unreadable = CANDLES.assign(high=float("nan"), low=float("nan"), close=float("nan"))
    with pytest.raises(ValueError):
        run(candles=unreadable)

def test_a_buy_expires_after_the_retry_days():
    """Prove a buy is given up only once it's older than LABEL_RETRY_DAYS"""
    limit = BUY.generated_at + timedelta(days=3)
    assert (expired(BUY, limit, 3), expired(BUY, limit + timedelta(seconds=1), 3)) == (False, True)
