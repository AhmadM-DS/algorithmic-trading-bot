"""
test_labels_walk.py
Unit tests for the shadow labeler's walk: where a simulated buy enters, which exit comes first, and its label
"""

#Standard Library
from datetime import datetime, timezone
from decimal import Decimal

#Third Party Libraries
import pandas as pd
import pytest

#Local Imports
from labels import Exit, label_pnl, walk

GENERATED_AT = datetime(2026, 12, 1, 15, 15, 7, tzinfo=timezone.utc)
"""10:15:07 New York: the cycle ran a few seconds into the 10:15 candle"""
CLOSE_AT = datetime(2026, 12, 1, 20, 50, tzinfo=timezone.utc)
"""15:50 New York: the bot's end-of-day close time"""
AS_OF = datetime(2026, 12, 1, 21, 15, tzinfo=timezone.utc)
"""After the close: every candle of the day is in"""

def candles(*rows, start: str = "2026-12-01 15:15") -> pd.DataFrame:
    """Build 1Min candles from (open, high, low, close) rows, one minute apart from start (UTC)"""
    return pd.DataFrame({"timestamp": pd.date_range(start, periods=len(rows), freq="1min", tz="UTC"),
                         "open": [r[0] for r in rows], "high": [r[1] for r in rows], "low": [r[2] for r in rows],
                         "close": [r[3] for r in rows], "volume": [1000] * len(rows)})

def run(frame: pd.DataFrame, stop: float = 98.0, target: float = 104.0, as_of: datetime = AS_OF):
    """Walk frame for a buy at GENERATED_AT with the default 2% / 4% stop and target around 100"""
    return walk(frame, time_frame="1Min", generated_at=GENERATED_AT, stop=stop, target=target, close_at=CLOSE_AT,
                as_of=as_of)

def test_target_reached_first_exits_at_the_target():
    """Prove a candle whose high reaches the target ends the trade at the target"""
    result = run(candles((100.0, 101.0, 99.5, 100.8), (100.8, 104.2, 100.5, 103.9), (103.9, 104.0, 97.0, 97.5)))
    assert (result.entry_price, result.exit_price, result.exit_reason) == (100.0, 104.0, "take_profit")

def test_stop_reached_first_exits_at_the_stop():
    """Prove a candle whose low reaches the stop ends the trade at the stop, before a later target"""
    result = run(candles((100.0, 100.6, 99.7, 100.4), (99.4, 99.9, 97.7, 97.9), (97.9, 105.0, 97.8, 104.5)))
    assert (result.exit_price, result.exit_reason) == (98.0, "stop_loss")

def test_stop_and_target_in_one_candle_count_as_the_stop():
    """Prove a candle that reaches both is counted as the stop, the cautious answer"""
    result = run(candles((100.0, 100.6, 99.7, 100.4), (100.4, 104.5, 97.5, 101.0)))
    assert (result.exit_price, result.exit_reason) == (98.0, "stop_loss")

def test_candle_opening_past_the_stop_exits_at_its_open():
    """Prove a gap down through the stop fills at the candle's open, worse than the stop"""
    result = run(candles((100.0, 100.6, 99.7, 99.9), (97.2, 97.6, 96.8, 97.0)))
    assert (result.exit_price, result.exit_reason) == (97.2, "stop_loss")

def test_candle_opening_past_the_target_exits_at_its_open():
    """Prove a gap up through the target fills at the candle's open, the better price, like a limit"""
    result = run(candles((100.0, 100.6, 99.7, 100.5), (105.1, 105.5, 104.9, 105.2)))
    assert (result.exit_price, result.exit_reason) == (105.1, "take_profit")

QUIET_DAY = pd.concat([candles((100.0, 100.6, 99.7, 100.4)),
                       candles((101.0, 101.3, 100.8, 101.1), (101.1, 101.4, 100.9, 101.2),
                               (101.2, 103.0, 97.0, 101.5), start="2026-12-01 20:48")], ignore_index=True)
"""Neither exit by 15:50; the 15:50 candle, which ends after the close time, reaches both"""

def test_neither_by_the_close_time_exits_at_the_last_candles_close():
    """Prove a buy that hits nothing leaves at the close of the candle ending at the close time, and candles after
    it don't count"""
    result = run(QUIET_DAY)
    assert (result.entry_price, result.exit_price, result.exit_reason) == (100.0, 101.2, "end_of_day")

def test_neither_before_the_day_is_over_gives_no_exit_yet():
    """Prove a buy that hits nothing while the data hasn't reached the close time isn't labeled yet"""
    assert run(QUIET_DAY.iloc[:2], as_of=datetime(2026, 12, 1, 20, 49, tzinfo=timezone.utc)) is None

def test_entry_is_the_open_of_the_candle_holding_the_signal_and_earlier_candles_dont_count():
    """Prove the buy enters at the open of the candle it fired in, and a stop reached the minute before is ignored"""
    result = run(candles((99.0, 99.5, 97.0, 99.4), (100.0, 104.1, 99.8, 104.0), start="2026-12-01 15:14"))
    assert (result.entry_price, result.exit_reason) == (100.0, "take_profit")

def test_thin_ticker_enters_at_the_next_candles_open():
    """Prove a buy with no candle in its minute enters at the open of the next candle that traded"""
    result = run(candles((100.3, 104.2, 100.1, 104.0), start="2026-12-01 15:18"))
    assert result.entry_price == 100.3

def test_no_candle_after_the_signal_gives_no_exit():
    """Prove a buy with nothing traded after it before the close time can't be labeled"""
    assert run(candles((99.0, 99.5, 97.0, 99.4), start="2026-12-01 15:10")) is None

def test_candle_not_closed_yet_doesnt_count():
    """Prove a stop reached in a candle that hasn't closed by as_of isn't seen yet"""
    as_of = datetime(2026, 12, 1, 15, 16, tzinfo=timezone.utc)
    assert run(candles((100.0, 100.6, 99.7, 100.4), (99.4, 99.9, 97.7, 97.9)), as_of=as_of) is None

def test_label_pnl_takes_the_cost_off_both_sides_per_share():
    """Prove label_pnl = (exit - entry - 2 x cost) x quantity, to four decimals"""
    assert label_pnl(Exit(100.0, 98.0, "stop_loss"), quantity=3, cost_per_share=0.01) == Decimal("-6.0600")
    assert label_pnl(Exit(100.0, 104.0, "take_profit"), quantity=3, cost_per_share=0.01) == Decimal("11.9400")

def test_label_pnl_of_a_buy_sized_zero_counts_one_share():
    """Prove a shadow buy the sizer gave 0 shares is labeled as 1 share"""
    assert label_pnl(Exit(10.0, 10.25, "end_of_day"), quantity=0, cost_per_share=0.01) == Decimal("0.2300")

@pytest.mark.parametrize("price", [float("nan"), float("inf")])
def test_label_pnl_of_an_unreadable_price_raises_instead_of_saving_it(price):
    """Prove a NaN or infinite price from a bad candle raises ValueError instead of becoming a label"""
    with pytest.raises(ValueError, match="price"):
        label_pnl(Exit(100.0, price, "end_of_day"), quantity=1, cost_per_share=0.01)
