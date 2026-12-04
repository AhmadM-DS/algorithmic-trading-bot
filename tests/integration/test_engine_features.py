"""
test_engine_features.py
Integration tests for features in the engine: built for each signal, saved with it, and never in the way of a signal,
a sell or the other tickers
"""

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
import ml
from cycle_samples import (CycleConnection, Notes, criticals, held_by_seller, inputs, priced, saved_signals,
                           seen_before)
from engine import run_cycle
from engine.errors import DataCheckWatch, ErrorWatch
from engine.keys import FeatureKey
from engine.strategies import run_strategies
from engine_samples import (CALENDAR, LIVE_PROFILE, Buyer, FakeDataClient, Recorder, Seller, ShortBuyer, TradingBroker,
                            ny)
from fill_samples import CommitCounter
from logger import ChangeLog, api_log
from risk_samples import add_strategy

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

def run(conn, strategy, tickers=("AAPL",)):
    """Run one due strategy on its tickers at NOW"""
    strategy_id = add_strategy(conn, name=strategy.NAME)
    return run_strategies(CommitCounter(conn), FakeDataClient(*tickers), [(strategy, strategy_id)],
                          watchlist=list(tickers), positions={}, now=NOW, calendar=CALENDAR, profile=LIVE_PROFILE,
                          error_watch=ErrorWatch(), fetch_watch=ChangeLog(api_log), check_watch=DataCheckWatch())

def saved_features(conn) -> list:
    """(side, feature_version, entry_price feature) per saved signal"""
    rows = conn.execute("SELECT s.side, s.feature_version, f.[value] FROM signals s LEFT JOIN signal_features f "
                        "ON f.signal_id = s.signal_id AND f.[name] = 'entry_price' ORDER BY s.signal_id").fetchall()
    return [tuple(row) for row in rows]

def alerts_about(notes: Notes, text: str) -> int:
    """How many alerts mention text"""
    return len([message for _, message in notes.sent if text in message])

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

    assert [alerts_about(notes, text) for text in ("Cycle step signals failed", "broken on AAPL (buyer)")] == [1, 1]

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

    assert (alerts_about(notes, "Cycle step features failed"), errors, len(saved_signals(bot_conn)),
            state.last_candle["buyer"]) == (1, [1, 1], 2, ny("2026-11-25 10:15"))
