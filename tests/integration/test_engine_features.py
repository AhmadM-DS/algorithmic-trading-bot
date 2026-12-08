"""
test_engine_features.py
Integration tests for features in the engine: built for each signal, saved with it, and never in the way of a signal,
a sell or the other tickers
"""

#Third Party Libraries
#Standard Library
from dataclasses import replace

#Third Party Libraries
import pandas as pd
import pyodbc
import pytest
import requests

#Local Imports
import engine.cycle
import ml
from cycle_samples import (CycleConnection, Notes, Swinger, criticals, held_by_seller, inputs, priced, saved_signals,
                           seen_before)
from engine import run_cycle
from engine.errors import DataCheckWatch, ErrorWatch
from engine.keys import FeatureKey, SnapshotKey, TimeFrameKey
from engine.strategies import run_strategies
from engine_samples import (CALENDAR, LIVE_PROFILE, Buyer, FakeDataClient, Recorder, Seller, ShortBuyer, TradingBroker,
                            alpaca_bars, ny)
from fill_samples import CommitCounter
from logger import ChangeLog, api_log
from risk import OpenPosition, PendingBuy, RiskContext, StrategyState
from risk_samples import add_strategy
from watchlist import Watchlist

NOW = ny("2026-11-25 10:20").to_pydatetime()
"""Mid-session: the 9:30, 9:45 and 10:00 candles are closed, 10:15 is still forming"""

FEATURES_DENIED = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'signal_features'")
"""A refused feature save that isn't a lost connection"""

class BrokenDict(dict):
    """Strategy features that can't be read"""

    def items(self):
        raise RuntimeError("no items")

class FeatureBuyer(Buyer):
    """Test-only strategy: Buyer that sends its own features (set per test)"""
    NAME = "feature_buyer"

    def __init__(self, strategy_features):
        self.strategy_features = strategy_features

    def generate_signal(self, ticker, candles, position):
        return self.make_signal(ticker=ticker, side="buy", reason="test", entry_price=candles["close"].iloc[-1],
                                features=self.strategy_features)

class SalesWhenAlerted(Notes):
    """Keeps what a broker had sold when each feature alert was sent"""

    def __init__(self, broker):
        super().__init__()
        self.broker, self.sold = broker, []

    def send(self, kind, message, asset=None):
        if "feature problem" in message:
            self.sold.append(self.broker.sells())
        return True

def run(conn, strategy, tickers=("AAPL",), *, client=None, strategy_id=None, fetch_watch=None, alert=None,
        context=None, positions=None):
    """Run one due strategy on its watchlist tickers at NOW, with SPY in the fetch unless a client is given; no risk
    snapshot unless given"""
    strategy_id = strategy_id or add_strategy(conn, name=strategy.NAME)
    return run_strategies(CommitCounter(conn), client or FakeDataClient(*tickers), [(strategy, strategy_id)],
                          watchlist=Watchlist(tuple(tickers)), positions=positions or {}, context=context,
                          now=NOW, calendar=CALENDAR, profile=LIVE_PROFILE, error_watch=ErrorWatch(),
                          fetch_watch=fetch_watch or ChangeLog(api_log), check_watch=DataCheckWatch(), alert=alert)

def snapshot(*states, positions=(), pending=()) -> RiskContext:
    """A risk snapshot at NOW holding these strategies, open positions and unfilled buys"""
    return RiskContext(as_of=NOW, equity=1000.0, buying_power=1000.0, strategies=states, open_positions=positions,
                       recent_exits=(), broker_positions=(), pending_buys=pending)

def position(position_id, strategy_id, ticker) -> OpenPosition:
    """10 shares of ticker bought at 3.0 for a day trade"""
    return OpenPosition(position_id, strategy_id, ticker, "day", 10, 3.0)

class OddHolding(Buyer):
    """Test-only strategy: Buyer whose AAPL signal carries a holding type that can't be looked up"""
    NAME = "odd_holding"

    def generate_signal(self, ticker, candles, position):
        signal = super().generate_signal(ticker, candles, position)
        return replace(signal, holding_type=["day"]) if ticker == "AAPL" else signal

BOT_FEATURES = {"open_positions", "strategy_open_positions", "strategy_pnl_today"}

def saved_values(conn, side="buy") -> dict:
    """{feature: value} of the newest saved signal on this side"""
    rows = conn.execute("SELECT f.[name], f.[value] FROM signal_features f WHERE f.signal_id = "
                        "(SELECT MAX(s.signal_id) FROM signals s WHERE s.side = ?)", (side,)).fetchall()
    return {row.name: row.value for row in rows}

def saved_features(conn) -> list:
    """(side, feature_version, entry_price feature) per saved signal"""
    rows = conn.execute("SELECT s.side, s.feature_version, f.[value] FROM signals s LEFT JOIN signal_features f "
                        "ON f.signal_id = s.signal_id AND f.[name] = 'entry_price' ORDER BY s.signal_id").fetchall()
    return [tuple(row) for row in rows]

def alerts_about(notes: Notes, text: str, kind: str = "health") -> int:
    """How many alerts of one kind (health unless told) mention text"""
    return len([message for sent_kind, message in notes.sent if sent_kind == kind and text in message])

@pytest.fixture
def broken_feature(use_features):
    """Make the one feature there is, "broken", raise on every signal"""
    use_features({"broken": lambda _: 1 / 0})

@pytest.fixture
def refused_buy(bot_conn) -> tuple:
    """A live buy whose feature rows were refused: (its broker, its connection, the cycle state after it)"""
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, state = TradingBroker(), seen_before()
    conn = CycleConnection(bot_conn, "INSERT INTO signal_features", FEATURES_DENIED)
    run_cycle(inputs(conn, {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker), state)
    return broker, conn, state

def buy_again(conn, state) -> TradingBroker:
    """Run the buyer's next candle with a working connection and return the broker it used"""
    broker = TradingBroker()
    state.last_candle["buyer"] = ny("2026-11-25 10:00")
    run_cycle(inputs(CycleConnection(conn), {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker), state)
    return broker

def test_candidate_carries_its_features_and_their_version(bot_conn):
    """Build the signal's features right after the strategy runs and hand them on with FEATURE_VERSION"""
    [candidate] = run(bot_conn, Buyer()).candidates

    assert (candidate.features.values["entry_price"], candidate.features.values["return_1"],
            candidate.features.version) == (3.0, 0.5, ml.FEATURE_VERSION)

def test_features_get_their_candles_even_past_the_strategy_lookback(bot_conn, use_features):
    """Fetch enough candles for the features, so what a feature sees never depends on the strategy's lookback"""
    use_features({"count": lambda inputs: len(inputs.candles)}, candles=3)

    [candidate] = run(bot_conn, ShortBuyer()).candidates

    assert candidate.features.values["count"] == 3.0

def test_calendar_too_short_for_the_features_still_runs_the_strategies(bot_conn, use_features):
    """Fetch what the calendar covers instead of failing the fetch: a feature never stops a strategy"""
    use_features({"fine": lambda _: 1.5}, candles=100_000)

    result = run(bot_conn, Buyer())

    assert ([c.signal.ticker for c in result.candidates], result.errors, result.alerts) == (["AAPL"], 0, [])

def test_broken_feature_keeps_its_signal_and_counts_one_error(bot_conn, use_features):
    """Keep the signal and its good features, and count the broken one in the cycle's errors"""
    use_features({"broken": lambda _: 1 / 0, "fine": lambda _: 1.5})

    result = run(bot_conn, Buyer())

    assert ([c.features.values for c in result.candidates], result.errors) == ([{"fine": 1.5}], 1)

def test_strategy_feature_is_carried_beside_the_shared_ones(bot_conn, use_features):
    """Hand on the strategy's own features under their prefix"""
    use_features({"fine": lambda _: 1.5})

    [candidate] = run(bot_conn, FeatureBuyer({"ema_20": 2.9})).candidates

    assert candidate.features.values == {"fine": 1.5, "strategy.ema_20": 2.9}

def test_builder_bug_keeps_every_signal_without_features(bot_conn):
    """Keep the signal, and the strategy's other tickers, when the builder itself breaks"""
    result = run(bot_conn, FeatureBuyer(BrokenDict(a=1.0)), tickers=("AAPL", "MSFT"))

    assert [(c.signal.ticker, c.features.values, c.features.version) for c in result.candidates] == [
        ("AAPL", {}, None), ("MSFT", {}, None)]

def test_shadow_buy_saves_its_features_through_the_whole_cycle(bot_conn):
    """Save a shadow buy's features and their version, from the strategy step to the signal's own rows"""
    add_strategy(bot_conn, name="buyer", mode="shadow")

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL")), seen_before())

    assert saved_features(bot_conn) == [("buy", ml.FEATURE_VERSION, 3.0)]

@pytest.mark.parametrize("account_error", [False, True])
def test_sell_saves_its_features_with_or_without_a_snapshot(bot_conn, account_error):
    """Save a sell's features when risk reviewed it and when there was no snapshot (D10), and send it both times"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10}, account_error=account_error)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    assert (saved_features(bot_conn), broker.sells()) == ([("sell", ml.FEATURE_VERSION, 3.0)], [("AAPL", 10)])

def test_sell_goes_out_when_its_features_cannot_be_saved(bot_conn):
    """Send a sell whose feature rows are refused, and leave "signal_features" failing so buys stop"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    conn = CycleConnection(bot_conn, "INSERT INTO signal_features", FEATURES_DENIED)

    run_cycle(inputs(conn, {"seller": Seller()}, data_client=priced("AAPL"), broker=broker), state)

    assert (broker.sells(), "signal_features" in state.failed_writes) == ([("AAPL", 10)], True)

def test_buy_is_rolled_back_and_not_sent_when_its_features_cannot_be_saved(refused_buy):
    """Send no buy whose feature rows are refused, and remember the failing save"""
    broker, conn, state = refused_buy

    assert (broker.buys(), conn.rollbacks, state.failed_writes) == ([], 1, {"signal_features"})

def test_next_buy_is_blocked_and_clears_the_failed_feature_save(bot_conn, refused_buy):
    """Skip the next cycle's buy as database_write_failed; saving its features clears the failure"""
    *_, state = refused_buy

    broker = buy_again(bot_conn, state)

    assert (broker.buys(), saved_signals(bot_conn)[1][5], state.failed_writes) == ([], "database_write_failed", set())

def test_buys_go_out_again_once_a_feature_row_saved(bot_conn, refused_buy):
    """Send the buy of the cycle after the failure cleared"""
    *_, state = refused_buy
    buy_again(bot_conn, state)

    broker = buy_again(bot_conn, state)

    assert len(broker.buys()) == 1

def test_failing_feature_is_remembered_between_ticks(bot_conn, broken_feature):
    """Alert a failing feature on the first candle's signal and not on the next"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    state, notes = seen_before(), Notes()

    for _ in range(2):
        state.last_candle["buyer"] = ny("2026-11-25 10:00")
        run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), notes=notes),
                  state)

    assert alerts_about(notes, "broken on AAPL (buyer)") == 1

def test_feature_alert_waits_for_the_sells(bot_conn, broken_feature):
    """Send a feature's alert only after the signal sell went out, since a slow Discord must not delay it"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})
    notes = SalesWhenAlerted(broker)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker,
                     notes=notes), seen_before())

    assert notes.sold == [[("AAPL", 10)]]

def test_feature_failure_of_a_cycle_that_lost_its_connection_alerts_next_time(bot_conn, broken_feature):
    """Alert a feature failure on the next tick when the connection was lost before it could be reported"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    lost = CycleConnection(bot_conn, "INSERT INTO signals", pyodbc.OperationalError("08S01", "link failure"))
    state, first, second = seen_before(), Notes(), Notes()

    run_cycle(inputs(lost, {"buyer": Buyer()}, data_client=priced("AAPL"), notes=first), state)
    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), notes=second), state)

    assert [alerts_about(notes, "broken on AAPL") for notes in (first, second)] == [0, 1]

def test_retired_strategy_feature_failures_are_closed_silently(bot_conn):
    """Close, with no alert, the feature failures of a strategy no longer running, and keep an active one's"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    state, notes, kept = seen_before(), Notes(), FeatureKey("gap", "recorder", "AAPL")
    state.feature_watch.failing = {kept, FeatureKey("gap", "gone", "AAPL")}

    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": Recorder()}, notes=notes), state)

    assert (state.feature_watch.failing, notes.sent) == ({kept}, [])

def test_features_are_reported_when_handling_the_signals_breaks(bot_conn, broken_feature, monkeypatch):
    """Alert a failing feature even when the cycle's signals step hits a bug"""
    def broken(*_):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle._Cycle._signals", broken)
    add_strategy(bot_conn, name="buyer", mode="shadow")
    notes = Notes()

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), notes=notes),
              seen_before())

    assert alerts_about(notes, "Cycle step signals failed", "critical") == 1
    assert alerts_about(notes, "broken on AAPL (buyer)") == 1

def test_bug_reporting_features_is_a_failed_step_and_the_signal_stays_saved(bot_conn, monkeypatch):
    """Alert a bug in the features step once over two cycles, and keep each cycle's signal and candle"""
    def broken(*_):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.features.FeatureWatch.update", broken)
    add_strategy(bot_conn, name="buyer", mode="shadow")
    state, notes, errors = seen_before(), Notes(), []

    for _ in range(2):
        state.last_candle["buyer"] = ny("2026-11-25 10:00")
        report = run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"),
                                  notes=notes), state)
        errors.append(report.errors)

    assert (alerts_about(notes, "Cycle step features failed", "critical"), errors, len(saved_signals(bot_conn)),
            state.last_candle["buyer"]) == (1, [1, 1], 2, ny("2026-11-25 10:15"))

def test_spy_is_fetched_with_the_tickers_and_reaches_the_features(bot_conn):
    """Ask for SPY in the same request and hand its candles to the features: 3.0 / 2.0 - 1 = 0.5"""
    client = FakeDataClient("AAPL")

    [candidate] = run(bot_conn, Buyer(), client=client).candidates

    assert "SPY" in client.requests[0].symbol_or_symbols
    assert candidate.features.values["spy_return_1"] == 0.5

def test_spy_is_not_handed_to_a_strategy_or_checked_unless_on_its_list(bot_conn):
    """Keep SPY's (stale) candles away from a strategy that doesn't list it and out of data_health"""
    client = FakeDataClient("AAPL", market=False)
    client.bars = pd.concat([alpaca_bars("AAPL"), alpaca_bars("SPY", ny_times=("09:30",))])
    recorder = Recorder()

    result = run(bot_conn, recorder, client=client)

    checked = bot_conn.execute("SELECT t.ticker FROM data_health d "
                               "JOIN tickers t ON t.ticker_id = d.ticker_id").fetchall()
    assert (set(recorder.seen), [row.ticker for row in checked], result.alerts) == ({"AAPL"}, [], [])

def without_spy(*tickers, error=None, fail=()) -> FakeDataClient:
    """priced(), but no SPY candles come with the fetch"""
    client = priced(*tickers)
    client.bars = FakeDataClient(*tickers, market=False).bars
    client.error, client.fail = error, set(fail)
    return client

class SalesWhenSpyAlerted(Notes):
    """Keeps what a broker had sold when each SPY alert was sent"""

    def __init__(self, broker):
        super().__init__()
        self.broker, self.sold = broker, []

    def send(self, kind, message, asset=None):
        if "SPY" in message:
            self.sold.append(self.broker.sells())
        return super().send(kind, message, asset)

def test_spy_alert_waits_for_the_sells(bot_conn):
    """Send the missing-SPY alert only after the signal sell went out, since a slow Discord must not delay it"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})
    notes = SalesWhenSpyAlerted(broker)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=without_spy("AAPL"), broker=broker,
                     notes=notes), seen_before())

    assert notes.sold == [[("AAPL", 10)]]

def test_missing_spy_alerts_once_and_once_more_when_it_is_back(bot_conn):
    """Alert when a fetch brings no SPY candles, not again while it lasts, and once when they're back"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    state, notes = seen_before(), Notes()
    for client in (without_spy("AAPL"), without_spy("AAPL"), priced("AAPL")):
        state.last_candle["buyer"] = ny("2026-11-25 10:00")
        run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=client, notes=notes), state)

    assert [alerts_about(notes, text) for text in ("No SPY candles came with the 15Min fetch",
                                                    "SPY 15Min candles are back")] == [1, 1]

def test_failed_fetch_keeps_the_spy_alert_open(bot_conn):
    """Neither close nor repeat the SPY alert on a tick whose fetch failed: nothing was learned about SPY"""
    add_strategy(bot_conn, name="buyer", mode="shadow")
    state, notes = seen_before(), Notes()
    state.fetch_watch.failing.add(TimeFrameKey("market", "15Min"))

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, notes=notes,
                     data_client=without_spy("AAPL", error=requests.exceptions.ConnectionError("down"),
                                             fail=("15Min",))), state)

    assert (TimeFrameKey("market", "15Min") in state.fetch_watch.failing, alerts_about(notes, "SPY")) == (True, 0)

def test_spy_alert_of_a_retired_time_frame_is_closed_silently(bot_conn):
    """Close, with no alert, the SPY alert of a time frame no strategy runs on any more"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    state, notes = seen_before(), Notes()
    state.fetch_watch.failing.add(TimeFrameKey("market", "30Min"))

    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": Recorder()}, notes=notes), state)

    assert (TimeFrameKey("market", "30Min") in state.fetch_watch.failing, alerts_about(notes, "SPY")) == (False, 0)

def test_live_buy_saves_the_bot_and_watchlist_features(bot_conn):
    """Save the bot's 1 open position (the seller's), none of the buyer's, no P/L yet, and AAPL as a screener hit"""
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="live")
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker,
                     screened=("AAPL",)), seen_before())

    saved = saved_values(bot_conn)
    assert {name: saved[name] for name in BOT_FEATURES | {"screened", "popular"}} == {
        "open_positions": 1.0, "strategy_open_positions": 0.0, "strategy_pnl_today": 0.0, "screened": 1.0,
        "popular": 0.0}

def test_shadow_buy_saves_the_bots_positions_but_not_its_own(bot_conn):
    """Leave out a shadow strategy's own numbers and keep the bot's; a popular ticker is saved as popular"""
    add_strategy(bot_conn, name="buyer", mode="shadow")

    run_cycle(inputs(CycleConnection(bot_conn), {"buyer": Buyer()}, data_client=priced("AAPL")), seen_before())

    saved = saved_values(bot_conn)
    assert ({name for name in saved if name in BOT_FEATURES}, saved["popular"]) == ({"open_positions"}, 1.0)

def test_sell_without_a_snapshot_saves_no_bot_features(bot_conn):
    """Leave every bot feature out when the risk snapshot failed, and keep the rest"""
    sample = held_by_seller(bot_conn)
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10}, account_error=True)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller()}, data_client=priced("AAPL"), broker=broker),
              seen_before())

    saved = saved_values(bot_conn, "sell")
    assert BOT_FEATURES.isdisjoint(saved) and "spy_return_1" in saved

def test_bot_features_come_from_the_strategys_own_numbers(bot_conn):
    """Save every open position and unfilled buy (4), the swinger's own (3) and its swing P/L today over its effective
    budget, -40 / 500 = -0.08, not its day P/L or its admin budget"""
    strategy_id = add_strategy(bot_conn, name="swinger")
    state = StrategyState(strategy_id, "live", effective_budget=500.0, name="swinger", budget=1000.0,
                          daily_pnl={"day": 25.0, "swing": -40.0})
    context = snapshot(state, positions=(position(1, strategy_id, "AAPL"), position(2, strategy_id, "MSFT"),
                                         position(3, strategy_id + 1, "AAPL")),
                       pending=(PendingBuy(strategy_id, "NVDA", 5, 3.0),))

    [candidate] = run(bot_conn, Swinger(), strategy_id=strategy_id, context=context).candidates

    assert [candidate.features.values[name] for name in ("open_positions", "strategy_open_positions",
                                                         "strategy_pnl_today")] == [4.0, 3.0, -0.08]

def test_held_ticker_saves_neither_screened_nor_popular(bot_conn):
    """Save a ticker the strategy runs on only because it holds it as 0 and 0, not as missing"""
    strategy_id = add_strategy(bot_conn, name="seller")

    [candidate] = run(bot_conn, Seller(), strategy_id=strategy_id, client=FakeDataClient("AAPL", "MSFT"),
                      positions={(strategy_id, "MSFT"): 10}).candidates

    assert (candidate.signal.ticker, candidate.features.values["screened"], candidate.features.values["popular"]) == (
        "MSFT", 0.0, 0.0)

def test_strategy_missing_from_the_snapshot_keeps_its_signal_without_bot_features(bot_conn):
    """Keep the signal and its other features, and count the missing strategy as one error"""
    strategy_id = add_strategy(bot_conn, name="buyer")

    result = run(bot_conn, Buyer(), strategy_id=strategy_id, context=snapshot())

    [candidate] = result.candidates
    assert (BOT_FEATURES & set(candidate.features.values), "spy_return_1" in candidate.features.values,
            result.errors) == (set(), True, 1)

def test_strategy_missing_from_the_snapshot_alerts_once_after_the_sells_and_on_recovery(bot_conn, monkeypatch):
    """Alert a running strategy the snapshot doesn't have once, not again while it lasts, and once when it's back"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    build = engine.cycle.build_context
    missing = []
    monkeypatch.setattr(engine.cycle, "build_context",
                        lambda *args, **kwargs: replace(build(*args, **kwargs), strategies=())
                        if missing.pop() else build(*args, **kwargs))
    state, notes = seen_before(), Notes()
    for gone in (True, True, False):
        missing.append(gone)
        state.last_candle["recorder"] = ny("2026-11-25 10:00")
        run_cycle(inputs(CycleConnection(bot_conn), {"recorder": Recorder()}, notes=notes), state)

    assert [alerts_about(notes, text) for text in ("recorder isn't in the risk snapshot",
                                                    "recorder is in the risk snapshot again")] == [1, 1]

def test_holding_type_that_cannot_be_looked_up_keeps_the_signal_and_the_other_tickers(bot_conn):
    """Keep a signal whose P/L can't be looked up by its holding type, with only that feature as a problem, and every
    other ticker"""
    strategy_id = add_strategy(bot_conn, name="odd_holding")
    context = snapshot(StrategyState(strategy_id, "live", effective_budget=500.0, name="odd_holding"))

    result = run(bot_conn, OddHolding(), ("AAPL", "MSFT"), strategy_id=strategy_id, context=context)

    problems = {c.signal.ticker: set(c.features.problems) for c in result.candidates}
    assert (problems, result.errors) == ({"AAPL": {"strategy_pnl_today"}, "MSFT": set()}, 1)

def test_snapshot_alert_of_a_retired_strategy_is_closed_silently(bot_conn):
    """Close, with no alert, the missing-from-the-snapshot alert of a strategy no longer running"""
    add_strategy(bot_conn, name="recorder", mode="shadow")
    state, notes = seen_before(), Notes()
    state.snapshot_watch.failing.add(SnapshotKey("gone"))

    run_cycle(inputs(CycleConnection(bot_conn), {"recorder": Recorder()}, notes=notes), state)

    assert (SnapshotKey("gone") in state.snapshot_watch.failing, notes.sent) == (False, [])

def test_time_frame_with_no_tickers_neither_fetches_spy_nor_judges_it(bot_conn):
    """Ask for no SPY candles, and leave the SPY alert alone, when none of the time frame's strategies has a ticker"""
    client = FakeDataClient("AAPL")

    result = run(bot_conn, Recorder(), tickers=(), client=client)

    assert (["SPY" in request.symbol_or_symbols for request in client.requests], result.market) == ([False], {})
