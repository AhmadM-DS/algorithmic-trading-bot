"""
test_engine_saving.py
Integration tests for the cycle's save step: a signal, its risk decision and its order review in one transaction,
and what a failed save does to failed_writes
"""

#Standard Library
from datetime import timedelta

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from engine.candidates import Candidate
from engine.saving import SignalStamp, save_signal, save_unreviewed_sell
from fill_samples import CommitCounter, FailingConnection
from ml import FeatureSet
from order_review import OrderFacts, TradePrice, review_order
from risk import RiskRequest, build_context
from risk_samples import FakeBroker, add_strategy, aware, db_now, open_position
from strategies.signals import Signal

DENIED = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'risk_decisions'")
"""A data / permission error: the connection still works"""

@pytest.fixture
def conn(bot_conn):
    """Return the test connection with its commits counted"""
    return CommitCounter(bot_conn)

FEATURES = {"entry_price": 10.0, "strategy.ema_20": 9.95}
"""What the feature builder found for the sample signal"""

def candidate(strategy_id, side="buy", ticker="AAPL", features=None, feature_version=None) -> Candidate:
    """A $10 day-trade buy (stop $9.80, target $10.40) or a sell, from the strategy "momentum" """
    buy = side == "buy"
    signal = Signal(side=side, time_frame="15Min", holding_type="day", entry_price=10.0,
                    stop_price=9.8 if buy else None, target_price=10.4 if buy else None, reason="breakout",
                    strategy_version="1.0.0", ticker=ticker, features={})
    return Candidate(strategy="momentum", strategy_id=strategy_id, signal=signal,
                     features=FeatureSet(features or {}, feature_version))

def reviewed(conn, item: Candidate, broker=None):
    """Review a candidate against a real snapshot, mid-session, with a fresh $10 trade"""
    now = aware(db_now(conn))
    context = build_context(conn, broker or FakeBroker(), now, "PAPER", failed_writes=frozenset())
    facts = OrderFacts(as_of=now, session_open=now - timedelta(hours=1), session_close=now + timedelta(hours=3),
                       price_feed="iex", max_price_age_seconds=120,
                       latest_trades={item.signal.ticker: TradePrice(10.0, now - timedelta(seconds=5))})
    request = RiskRequest(signal=item.signal, strategy_id=item.strategy_id, price=item.signal.entry_price)
    return review_order(request, context, facts), context, now

def stamp(now) -> SignalStamp:
    """Return the cycle's stamp at now"""
    return SignalStamp(generated_at=now, git_commit="a" * 40, market_data_plan="delayed", data_feed="sip")

def saved_rows(conn, signal_id) -> tuple:
    """Return (taken, quantity, risk decision rows, order review rows) for one signal"""
    signal = conn.execute("SELECT taken, quantity FROM signals WHERE signal_id = ?", (signal_id,)).fetchone()
    decisions = conn.execute("SELECT COUNT(risk_decision_id) FROM risk_decisions WHERE signal_id = ?",
                             (signal_id,)).fetchone()[0]
    reviews = conn.execute("SELECT COUNT(signal_id) FROM order_reviews WHERE signal_id = ?",
                           (signal_id,)).fetchone()[0]
    return signal.taken, signal.quantity, decisions, reviews

def saved_features(conn, signal_id) -> tuple:
    """Return (feature_version, {name: value}) for one signal"""
    version = conn.execute("SELECT feature_version FROM signals WHERE signal_id = ?", (signal_id,)).fetchone()[0]
    rows = conn.execute("SELECT [name], [value] FROM signal_features WHERE signal_id = ?", (signal_id,)).fetchall()
    return version, {row.name: row.value for row in rows}

def test_taken_buy_saves_signal_decision_and_review_in_one_commit(conn):
    """Save the signal, its risk decision and its price check together, commit once and return the signal_id"""
    item = candidate(add_strategy(conn))
    review, context, now = reviewed(conn, item)
    failed_writes = set()

    signal_id = save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=failed_writes)

    assert saved_rows(conn, signal_id) == (True, review.decision.approved_quantity, 1, 1)
    assert (review.decision.approved_quantity > 0, conn.commits, failed_writes) == (True, 1, set())

def test_shadow_buy_is_saved_skipped_with_every_reason_and_its_decision(conn):
    """Save a shadow buy with quantity 0 and taken = 0, still with its risk decision and price check"""
    item = candidate(add_strategy(conn, mode="shadow"))
    review, context, now = reviewed(conn, item)

    signal_id = save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=set())

    codes = [row.code for row in conn.execute(
        "SELECT r.code FROM signal_skip_reasons s JOIN skip_reasons r ON r.skip_reason_id = s.skip_reason_id "
        "WHERE s.signal_id = ? ORDER BY r.[priority]", (signal_id,)).fetchall()]
    assert saved_rows(conn, signal_id) == (False, 0, 1, 1)
    assert codes == list(review.decision.failed_checks) and codes[0] == "shadow"

def test_sell_saves_signal_and_decision_without_a_review(conn):
    """Save a sell and its risk decision; a sell has no price check, so no order_reviews row"""
    strategy_id = add_strategy(conn)
    open_position(conn, strategy_id, shares=5)
    item = candidate(strategy_id, side="sell")
    review, context, now = reviewed(conn, item, FakeBroker(positions={"AAPL": 5}))

    signal_id = save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=set())

    assert saved_rows(conn, signal_id) == (True, 5, 1, 0)

def test_failed_save_rolls_back_returns_none_and_is_recorded_until_it_works(conn):
    """Roll back a failed risk decision save, return None and keep it in failed_writes until it saves again"""
    item = candidate(add_strategy(conn))
    review, context, now = reviewed(conn, item)
    failing = FailingConnection(conn._conn, "INSERT INTO risk_decisions", DENIED)
    failed_writes = set()

    result = save_signal(failing, item, review, context, stamp=stamp(now), failed_writes=failed_writes)
    after_failure = set(failed_writes)
    save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=failed_writes)

    assert (result, failing.commits, failing.rollbacks, after_failure) == (None, 0, 1, {"risk_decisions"})
    assert failed_writes == set()

def test_lost_connection_is_raised_and_not_recorded_as_a_failed_write(conn):
    """Raise a lost connection so the cycle ends, after asking for a rollback; failed_writes stays as it was"""
    item = candidate(add_strategy(conn))
    review, context, now = reviewed(conn, item)
    lost = pyodbc.OperationalError("08S01", "Communication link failure")
    failing = FailingConnection(conn._conn, "INSERT INTO risk_decisions", lost)
    failed_writes = {"order_reviews"}

    with pytest.raises(pyodbc.OperationalError, match="Communication link failure"):
        save_signal(failing, item, review, context, stamp=stamp(now), failed_writes=failed_writes)

    assert (failing.commits, failing.rollbacks, failed_writes) == (0, 1, {"order_reviews"})

def test_bug_is_rolled_back_and_raised_without_touching_failed_writes(conn):
    """Raise a bug (not a database error) after asking for a rollback, so the per-ticker try records it"""
    item = candidate(add_strategy(conn))
    review, context, now = reviewed(conn, item)
    failing = FailingConnection(conn._conn, "INSERT INTO order_reviews", ValueError("bad value"))
    failed_writes = set()

    with pytest.raises(ValueError, match="bad value"):
        save_signal(failing, item, review, context, stamp=stamp(now), failed_writes=failed_writes)

    assert (failing.commits, failing.rollbacks, failed_writes) == (0, 1, set())

def test_successful_sell_does_not_clear_a_failing_order_review(conn):
    """Keep "order_reviews" failing after a sell saves, since a sell never writes an order review"""
    strategy_id = add_strategy(conn)
    open_position(conn, strategy_id, shares=5)
    item = candidate(strategy_id, side="sell")
    review, context, now = reviewed(conn, item, FakeBroker(positions={"AAPL": 5}))
    failed_writes = {"order_reviews", "risk_decisions"}

    save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=failed_writes)

    assert failed_writes == {"order_reviews"}

def test_signal_saves_its_features_and_feature_version_in_the_same_commit(conn):
    """Save one signal_features row per feature and the builder's version on the signal, with one commit"""
    item = candidate(add_strategy(conn), features=FEATURES, feature_version="1.0.0")
    review, context, now = reviewed(conn, item)

    signal_id = save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=set())

    assert (saved_features(conn, signal_id), conn.commits) == (("1.0.0", FEATURES), 1)

def test_sell_saved_without_a_review_saves_its_features(conn):
    """Save the features of a sell decided without a risk snapshot too"""
    item = candidate(add_strategy(conn), side="sell", features={"entry_price": 10.0}, feature_version="1.0.0")

    signal_id = save_unreviewed_sell(conn, item, quantity=5, skip_reasons=(), stamp=stamp(aware(db_now(conn))),
                                     failed_writes=set())

    assert saved_features(conn, signal_id) == ("1.0.0", {"entry_price": 10.0})

def test_signal_with_no_features_saves_no_version(conn):
    """Leave feature_version NULL and save no rows when the builder never ran"""
    item = candidate(add_strategy(conn))
    review, context, now = reviewed(conn, item)

    signal_id = save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=set())

    assert saved_features(conn, signal_id) == (None, {})

def test_failed_feature_save_rolls_back_the_signal_and_is_recorded_until_it_works(conn):
    """Roll back a signal whose features can't be saved, keeping "signal_features" failing until they save"""
    item = candidate(add_strategy(conn), features=FEATURES, feature_version="1.0.0")
    review, context, now = reviewed(conn, item)
    denied = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'signal_features'")
    failing = FailingConnection(conn._conn, "INSERT INTO signal_features", denied)
    failed_writes = set()

    result = save_signal(failing, item, review, context, stamp=stamp(now), failed_writes=failed_writes)
    after_failure = set(failed_writes)
    save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=failed_writes)

    assert (result, failing.commits, failing.rollbacks, after_failure) == (None, 0, 1, {"signal_features"})
    assert failed_writes == set()

def test_save_with_no_feature_rows_does_not_clear_failing_features(conn):
    """Keep "signal_features" failing after a signal with no features saves, since it wrote no feature row"""
    item = candidate(add_strategy(conn), feature_version="1.0.0")
    review, context, now = reviewed(conn, item)
    failed_writes = {"signal_features"}

    save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=failed_writes)

    assert failed_writes == {"signal_features"}

def test_saved_signal_clears_every_step_that_wrote_a_row(conn):
    """Clear each failing save a buy with features made again, the signal row's included"""
    item = candidate(add_strategy(conn), features=FEATURES, feature_version="1.0.0")
    review, context, now = reviewed(conn, item)
    failed_writes = {"signals", "signal_features", "risk_decisions", "order_reviews", "orders"}

    save_signal(conn, item, review, context, stamp=stamp(now), failed_writes=failed_writes)

    assert failed_writes == {"orders"}
