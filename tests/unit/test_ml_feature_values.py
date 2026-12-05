"""
test_ml_feature_values.py
Unit tests for what each shared feature calculates: the signal, ticker and time groups, against hand-made tables
"""

#Standard Library
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

#Third Party Libraries
import pandas as pd
import pytest

#Local Imports
from ml import FEATURE_NAMES, BotInputs, MarketInputs, build_features, feature_candles
from strategies import Signal

CANDLES_READ = feature_candles("stock")
"""The most candles any stock feature reads"""

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
"""10:00 New York on a Tuesday (winter, UTC-5)"""

BUY = Signal(side="buy", time_frame="15Min", holding_type="day", entry_price=10.0, stop_price=9.8, target_price=10.4,
             reason="test", strategy_version="1.0.0", ticker="AAPL", features={})
"""A day-trade buy risking 0.2 to make 0.4"""

SELL = Signal(side="sell", time_frame="15Min", holding_type="day", entry_price=10.0, stop_price=None,
              target_price=None, reason="test", strategy_version="1.0.0", ticker="AAPL", features={})
"""A sell, which has no stop or target"""

def session(day: date, open_at: str = "14:30", close_at: str = "21:00") -> dict:
    """One calendar day with its UTC open and close"""
    return {"open": pd.Timestamp(f"{day} {open_at}", tz="UTC"), "close": pd.Timestamp(f"{day} {close_at}", tz="UTC")}

CALENDAR = {day: session(day) for day in (date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1))}
"""Friday (after Thanksgiving), Monday and Tuesday"""

def candles(closes, volumes=None, opens=None, last_start="2026-12-01 14:45", step="15min") -> pd.DataFrame:
    """Closed candles ending with the one that starts at last_start (UTC), one per close"""
    count = len(closes)
    return pd.DataFrame({"timestamp": pd.date_range(end=pd.Timestamp(last_start, tz="UTC"), periods=count, freq=step),
                         "open": list(opens or closes), "high": list(closes), "low": list(closes),
                         "close": list(closes), "volume": list(volumes or [100] * count)})

def two_days(previous_closes, today_opens, previous_day="2026-11-30") -> pd.DataFrame:
    """15Min candles ending a previous day at its close, then today's from the open (close = open)"""
    before = candles(previous_closes, last_start=f"{previous_day} 20:45")
    today = candles(today_opens, last_start=f"2026-12-01 {14 + (30 + 15 * (len(today_opens) - 1)) // 60}:"
                                            f"{(30 + 15 * (len(today_opens) - 1)) % 60:02d}")
    return pd.concat([before, today], ignore_index=True)

LIVE = BotInputs(open_positions=3, strategy_mode="live", strategy_open_positions=1,
                 strategy_daily_pnl={"day": -50.0}, strategy_budget=1000.0)
"""A live strategy holding 1 of the bot's 3 positions, down 50 on a 1000 budget today"""

def values(signal=BUY, frame=None, now=NOW, calendar=CALENDAR, spy=None, bot=None, source="popular") -> dict:
    """Build the features and return the saved values, checking that nothing was a problem"""
    frame = candles([10.0, 10.1]) if frame is None else frame
    built = build_features(signal, MarketInputs(ticker="AAPL", time_frame="15Min", holding_type=signal.holding_type,
                                                candles=frame, market_candles=spy, bot=bot, watchlist_source=source,
                                                now=now, calendar=calendar, asset_class="stock"))
    assert built.problems == {}
    return built.values

def test_stop_distance_is_the_fraction_below_the_entry():
    """Save (10.0 - 9.8) / 10.0 = 0.02"""
    assert values()["stop_distance"] == pytest.approx(0.02)

def test_target_distance_is_the_fraction_above_the_entry():
    """Save (10.4 - 10.0) / 10.0 = 0.04"""
    assert values()["target_distance"] == pytest.approx(0.04)

def test_reward_to_risk_is_the_reward_over_the_risk():
    """Save 0.4 of reward over 0.2 of risk = 2.0"""
    assert values()["reward_to_risk"] == pytest.approx(2.0)

def test_sell_saves_no_stop_target_or_reward_to_risk():
    """Leave out what a sell doesn't have"""
    assert {"stop_distance", "target_distance", "reward_to_risk"}.isdisjoint(values(SELL))

def test_buy_without_a_target_still_saves_its_stop_distance():
    """Save what can be calculated when only the target is missing"""
    saved = values(replace(BUY, target_price=None))

    assert saved["stop_distance"] == pytest.approx(0.02)
    assert {"target_distance", "reward_to_risk"}.isdisjoint(saved)

@pytest.mark.parametrize("stop, distance", [(10.5, -0.05), (10.0, 0.0)])
def test_stop_at_or_above_the_entry_keeps_its_distance_but_has_no_reward_to_risk(stop, distance):
    """Save a stop above the entry as a negative distance, (10.0 - 10.5) / 10.0; there's no risk to divide by"""
    saved = values(replace(BUY, stop_price=stop))

    assert saved["stop_distance"] == pytest.approx(distance)
    assert "reward_to_risk" not in saved

def test_returns_compare_the_last_close_with_the_one_n_candles_earlier():
    """Save 121/110 - 1 = 0.1 over 1 candle, 121/100 - 1 = 0.21 over 5, 121/50 - 1 = 1.42 over 20"""
    closes = [50.0] + [80.0] * 14 + [100.0, 90.0, 95.0, 105.0, 110.0, 121.0]

    saved = values(frame=candles(closes))

    assert [saved[f"return_{n}"] for n in (1, 5, 20)] == pytest.approx([0.1, 0.21, 1.42])

def test_return_without_enough_candles_is_left_out():
    """Leave out return_5 with 5 candles (it needs 6), and keep return_1"""
    saved = values(frame=candles([10.0] * 5))

    assert saved["return_1"] == pytest.approx(0.0)
    assert {"return_5", "return_20"}.isdisjoint(saved)

def test_return_from_a_zero_close_is_left_out():
    """Leave out a return whose starting close is 0 instead of dividing by it"""
    assert "return_1" not in values(frame=candles([0.0, 10.0]))

def test_volatility_is_the_spread_of_the_last_20_log_returns():
    """Save the standard deviation of ten +0.1 and ten -0.1 log returns: sqrt(20 * 0.01 / 19) = 0.102598"""
    up = 2.718281828459045 ** 0.1
    closes = [10.0 * up if i % 2 else 10.0 for i in range(21)]

    assert values(frame=candles(closes))["volatility_20"] == pytest.approx(0.102598, abs=1e-6)

def test_volatility_includes_the_oldest_of_its_20_returns():
    """Save one doubling 20 candles ago and no move since: ln(2) / sqrt(20) = 0.154992"""
    assert values(frame=candles([10.0] + [20.0] * 20))["volatility_20"] == pytest.approx(0.154992, abs=1e-6)

def test_relative_volume_includes_the_oldest_of_its_20_candles():
    """Save 400 / ((2100 + 19 x 100) / 20) = 2.0"""
    saved = values(frame=candles([10.0] * 21, volumes=[2100] + [100] * 19 + [400]))

    assert saved["relative_volume_20"] == pytest.approx(2.0)

def test_relative_volume_compares_the_last_candle_with_the_20_before_it():
    """Save 300 / 100 = 3.0; the last candle isn't in its own average, nor is one from 21 candles before"""
    saved = values(frame=candles([10.0] * 22, volumes=[9999] + [100] * 20 + [300]))

    assert saved["relative_volume_20"] == pytest.approx(3.0)

def test_relative_volume_after_no_volume_is_left_out():
    """Leave out relative volume when the 20 candles before traded nothing"""
    assert "relative_volume_20" not in values(frame=candles([10.0] * 21, volumes=[0] * 20 + [300]))

def test_gap_compares_todays_open_with_the_previous_sessions_close():
    """Save 10.5 / 10.0 - 1 = 0.05 from today's first open and the last close before it, not today's later opens"""
    assert values(frame=two_days([9.0, 10.0], [10.5, 11.0]))["gap"] == pytest.approx(0.05)

def test_gap_reaches_the_previous_close_from_the_last_15min_candle_of_the_day():
    """Save the gap on a full session's 26 candles plus the previous close: 10.5 / 10.0 - 1 = 0.05"""
    frame = two_days([10.0], [10.5] + [11.0] * 25)

    assert values(frame=frame, now=datetime(2026, 12, 1, 21, 0, tzinfo=timezone.utc))["gap"] == pytest.approx(0.05)

def test_gap_is_left_out_when_the_candles_do_not_reach_the_previous_session():
    """Leave out the gap when every candle is from today"""
    assert "gap" not in values(frame=candles([10.0, 10.1]))

def test_gap_is_left_out_before_todays_first_candle_closes():
    """Leave out the gap when the newest candle is still from the previous session"""
    assert "gap" not in values(frame=candles([10.0, 10.1], last_start="2026-11-30 20:45"))

def test_gap_is_left_out_when_the_last_close_is_older_than_the_previous_session():
    """Leave out the gap of a ticker that didn't trade on the previous trading day (a halt)"""
    assert "gap" not in values(frame=two_days([10.0], [10.5], previous_day="2026-11-27"))

def test_gap_skips_the_weekend_to_the_previous_trading_day():
    """Use Friday's close on a Monday: 10.5 / 10.0 - 1 = 0.05"""
    friday, monday = candles([10.0], last_start="2026-11-27 20:45"), candles([10.5], last_start="2026-11-30 14:30")

    saved = values(frame=pd.concat([friday, monday], ignore_index=True),
                   now=datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc))

    assert saved["gap"] == pytest.approx(0.05)

@pytest.mark.parametrize("previous, today, closes_at, opens_at, now_hour", [
    (date(2026, 11, 30), date(2026, 12, 1), "20:45", "14:30", 25),
    (date(2026, 3, 6), date(2026, 3, 9), "20:45", "13:30", 14),
    (date(2026, 11, 27), date(2026, 11, 30), "17:45", "14:30", 15)])
def test_gap_uses_new_york_days(previous, today, closes_at, opens_at, now_hour):
    """Save 10.5 / 10.0 - 1 = 0.05 at 20:00 New York (already the next day in UTC), over the March clock change, and
    after a half day"""
    frame = pd.concat([candles([10.0], last_start=f"{previous} {closes_at}"),
                       candles([10.5], last_start=f"{today} {opens_at}")], ignore_index=True)
    now = datetime(today.year, today.month, today.day, tzinfo=timezone.utc) + timedelta(hours=now_hour)

    assert values(frame=frame, now=now, calendar={day: session(day) for day in (previous, today)})["gap"] == (
        pytest.approx(0.05))

@pytest.mark.parametrize("now, hours", [(NOW, 10.0), (datetime(2026, 7, 1, 14, 30, tzinfo=timezone.utc), 10.5)])
def test_time_of_day_is_the_new_york_hour_in_winter_and_summer(now, hours):
    """Save 15:00 UTC as 10.0 in winter and 14:30 UTC as 10.5 in summer (daylight saving)"""
    assert values(now=now)["time_of_day"] == pytest.approx(hours)

def test_weekday_is_new_yorks_not_utcs():
    """Save Friday (4) at 20:00 New York, when it's already Saturday in UTC"""
    assert values(now=datetime(2026, 12, 5, 1, 0, tzinfo=timezone.utc))["weekday"] == 4.0

def test_minutes_since_open_count_from_the_calendars_open():
    """Save 30 minutes at 10:00 after a 9:30 open, and 15 after an unusual 9:45 one"""
    late = {date(2026, 12, 1): session(date(2026, 12, 1), open_at="14:45")}

    assert (values()["minutes_since_open"], values(calendar=late)["minutes_since_open"]) == (30.0, 15.0)

def test_minutes_since_open_is_zero_at_the_open():
    """Save 0 at exactly the open, the session's first moment"""
    assert values(now=NOW - timedelta(minutes=30))["minutes_since_open"] == 0.0

@pytest.mark.parametrize("now, calendar", [(NOW, {}), (NOW - timedelta(hours=1), CALENDAR)])
def test_minutes_since_open_is_left_out_without_an_open_yet(now, calendar):
    """Leave it out on a day that isn't in the calendar and before the open"""
    assert "minutes_since_open" not in values(now=now, calendar=calendar)

@pytest.mark.parametrize("count", range(CANDLES_READ + 2))
def test_too_few_candles_is_never_a_problem(count):
    """Return None, never raise, at every history length from no candles up"""
    values(frame=candles([10.0] * count) if count else candles([10.0]).head(0))

def test_every_feature_has_a_value_on_exactly_its_declared_candles():
    """Show each declared candle count is enough: a full set comes out of exactly CANDLES_READ candles"""
    frame = two_days([10.0] * (CANDLES_READ - 2), [10.5, 11.0])

    assert (len(frame), set(values(frame=frame, spy=frame, bot=LIVE))) == (CANDLES_READ, set(FEATURE_NAMES))

def test_longer_history_gives_the_same_features():
    """Get the same features whichever strategy's longer lookback was fetched (no training-serving skew)"""
    frame = two_days([10.0 + i / 10 for i in range(60)], [17.0, 16.5])

    tail = frame.tail(CANDLES_READ).reset_index(drop=True)

    assert values(frame=frame, spy=frame, bot=LIVE) == values(frame=tail, spy=tail, bot=LIVE)

def full_session(day: str = "2026-11-30") -> pd.DataFrame:
    """One whole 15Min session (26 candles, 9:30 to 15:45 New York), closes rising by 0.1"""
    return candles([10.0 + i / 10 for i in range(26)], last_start=f"{day} 20:45")

def test_lag_seconds_is_the_time_since_the_newest_candle_ended():
    """Save 1200: the 14:45 candle ended at 15:00 UTC and it's 15:20"""
    assert values(now=NOW + timedelta(minutes=20))["lag_seconds"] == 1200.0

def test_missing_candles_counts_only_the_gaps_inside_the_newest_21_candles():
    """Save 2 for the 11:15 and 12:30 candles missing among the newest 21; the 9:45 one is older and not counted"""
    frame = full_session().drop(index=[1, 7, 12]).reset_index(drop=True)

    saved = values(frame=frame, now=datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc))

    assert saved["missing_candles_20"] == 2.0

def test_missing_candles_is_left_out_with_fewer_than_21_candles():
    """Leave it out when the newest 21 candles aren't there, so its span is always the same"""
    assert "missing_candles_20" not in values(frame=full_session().tail(20).reset_index(drop=True),
                                              now=datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc))

def test_spy_returns_compare_spys_last_close_with_earlier_ones():
    """Save SPY's 121/110 - 1 = 0.1 over 1 candle and 121/100 - 1 = 0.21 over 5, beside the ticker's own"""
    spy = candles([80.0] * 15 + [100.0, 90.0, 95.0, 105.0, 110.0, 121.0])

    saved = values(spy=spy)

    assert [saved["spy_return_1"], saved["spy_return_5"]] == pytest.approx([0.1, 0.21])
    assert saved["return_1"] == pytest.approx(0.01)

@pytest.mark.parametrize("spy", [None, candles([10.0]).head(0)])
def test_spy_features_are_left_out_without_spy_candles(spy):
    """Leave every SPY feature out when the fetch brought no SPY candles"""
    assert not {name for name in values(spy=spy) if name.startswith("spy_")}

def test_spy_features_are_left_out_when_spy_is_older_than_the_ticker():
    """Leave them out when SPY's newest candle is older than the ticker's, so a stale SPY never passes as now"""
    assert not {name for name in values(spy=candles([10.0, 10.1], last_start="2026-12-01 14:30"))
                if name.startswith("spy_")}

def test_spy_newer_than_a_thin_ticker_is_used():
    """Use SPY when the ticker missed its newest candle: SPY is still what was known"""
    saved = values(frame=candles([10.0, 10.1], last_start="2026-12-01 14:30"), spy=candles([10.0, 11.0]))

    assert saved["spy_return_1"] == pytest.approx(0.1)

def test_spy_day_return_compares_the_last_close_with_todays_first_open():
    """Save 11.0 / 10.0 - 1 = 0.1 from today's first open, not the previous session's"""
    spy = two_days([9.0, 9.5], [10.0, 10.5, 11.0])

    assert values(frame=spy, spy=spy, now=NOW + timedelta(minutes=15))["spy_day_return"] == pytest.approx(0.1)

def test_spy_day_return_is_left_out_before_todays_first_candle_closes():
    """Leave it out while SPY's newest candle is still the previous session's"""
    spy = candles([10.0, 10.1], last_start="2026-11-30 20:45")

    assert "spy_day_return" not in values(frame=spy, spy=spy)

def test_bot_features_come_from_a_live_strategys_numbers():
    """Save 3 open positions, 1 of them this strategy's, and -50 / 1000 = -0.05 of its budget lost today"""
    saved = values(bot=LIVE)

    assert [saved["open_positions"], saved["strategy_open_positions"], saved["strategy_pnl_today"]] == (
        pytest.approx([3.0, 1.0, -0.05]))

@pytest.mark.parametrize("bot", [replace(LIVE, strategy_mode="shadow"), replace(LIVE, strategy_mode="off"),
                                 replace(LIVE, strategy_budget=0.0)])
def test_strategy_features_are_left_out_unless_it_trades_live_with_a_budget(bot):
    """Leave out a shadow, off or unbudgeted strategy's own numbers (a 0 would read as flat), and keep the bot's"""
    saved = values(bot=bot)

    assert saved["open_positions"] == 3.0
    assert {"strategy_open_positions", "strategy_pnl_today"}.isdisjoint(saved)

def test_bot_features_are_left_out_without_a_risk_snapshot():
    """Leave out every bot feature when the cycle had no risk snapshot"""
    assert {"open_positions", "strategy_open_positions", "strategy_pnl_today"}.isdisjoint(values(bot=None))

@pytest.mark.parametrize("source, flags", [("screened", (1.0, 0.0)), ("popular", (0.0, 1.0)), ("held", (0.0, 0.0))])
def test_watchlist_features_say_how_the_ticker_got_on_the_list(source, flags):
    """Save screener hits, the popular fill, and tickers there only for a position as 1 / 0 pairs"""
    saved = values(source=source)

    assert (saved["screened"], saved["popular"]) == flags

def five_minute_values(today_candles: int) -> dict:
    """The features of a 5Min buy whose SPY has traded today_candles 5Min candles since the 9:30 open, rising by 0.1"""
    last = pd.Timestamp("2026-12-01 14:30", tz="UTC") + timedelta(minutes=5 * (today_candles - 1))
    spy = candles([10.0 + i / 10 for i in range(today_candles)], last_start=f"{last:%Y-%m-%d %H:%M}", step="5min")
    signal = replace(BUY, time_frame="5Min")
    now = (spy["timestamp"].iloc[-1] + timedelta(minutes=5)).to_pydatetime()
    built = build_features(signal, MarketInputs(ticker="AAPL", time_frame="5Min", holding_type="day", candles=spy,
                                                market_candles=spy, bot=None, watchlist_source="popular", now=now,
                                                calendar=CALENDAR, asset_class="stock"))
    return built.values

def test_spy_day_return_on_5min_reaches_the_open_early_in_the_day():
    """Save 12.5 / 10.0 - 1 = 0.25 at 11:40, while the newest 26 candles still start at the 9:30 open"""
    assert five_minute_values(26)["spy_day_return"] == pytest.approx(0.25)

def test_spy_day_return_is_left_out_once_its_candles_no_longer_reach_the_open():
    """Leave it out on 5Min after 11:40 instead of saving a 26-candle return as the day's"""
    assert "spy_day_return" not in five_minute_values(40)

def test_strategy_pnl_today_is_the_signals_own_holding_type():
    """Save a swing signal's swing P/L, 20 / 1000 = 0.02, not the day P/L beside it"""
    bot = replace(LIVE, strategy_daily_pnl={"day": -50.0, "swing": 20.0})

    swing = values(replace(BUY, holding_type="swing"), bot=bot)

    assert swing["strategy_pnl_today"] == pytest.approx(0.02)

def test_strategy_pnl_today_is_zero_when_nothing_of_that_holding_type_closed():
    """Save 0 when the strategy closed nothing of the signal's holding type today"""
    assert values(replace(BUY, holding_type="swing"), bot=LIVE)["strategy_pnl_today"] == 0.0
