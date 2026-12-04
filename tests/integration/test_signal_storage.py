"""
test_signal_storage.py
Integration tests for saving signals: the row, its skip reasons, the column sizes, and that the caller commits
"""

#Standard Library
from datetime import datetime, timezone
from decimal import Decimal

#Third Party Libraries
import pytest

#Local Imports
from fill_samples import CommitCounter
from risk_samples import add_strategy
from storage.signals import insert_signal, insert_signal_features
from strategies.signals import REASON_LENGTH, TICKER_LENGTH, VERSION_LENGTH

GENERATED_AT = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)
"""The cycle's real now, timezone-aware the way the engine stamps it"""

class CountingConnection:
    """Counts the statements its cursors run, each one a round trip to the database"""

    def __init__(self, conn):
        self._conn, self.statements = conn, 0

    def cursor(self):
        return self

    def execute(self, sql, *params):
        self.statements += 1
        return self._conn.execute(sql, *params)

def signal_values(strategy_id, **changes) -> dict:
    """A taken day-trade buy; each test changes what it needs"""
    values = {"side": "buy", "time_frame": "15Min", "holding_type": "day", "ticker": "AAPL",
              "strategy_id": strategy_id, "quantity": 5, "stop_price": 9.8, "target_price": 10.4,
              "reason": "breakout", "strategy_version": "1.0.0", "generated_at": GENERATED_AT, "source": "live",
              "git_commit": "a" * 40, "market_data_plan": "delayed", "data_feed": "sip", "skip_reasons": ()}
    return {**values, **changes}

def saved_signal(conn, signal_id):
    """Read one signals row back with its ticker"""
    return conn.execute(
        "SELECT s.side, s.time_frame, s.holding_type, t.ticker, s.strategy_id, s.quantity, s.stop_price, "
        "s.target_price, s.reason, s.strategy_version, s.generated_at, s.taken, s.[source], s.git_commit, "
        "s.market_data_plan, s.data_feed, s.model_version, s.probability, s.primary_skip_reason_id "
        "FROM signals s JOIN tickers t ON t.ticker_id = s.ticker_id WHERE s.signal_id = ?",
        (signal_id,),
    ).fetchone()

def saved_skip_codes(conn, signal_id) -> list:
    """Read a signal's skip codes, in priority order"""
    rows = conn.execute(
        "SELECT r.code FROM signal_skip_reasons s JOIN skip_reasons r ON r.skip_reason_id = s.skip_reason_id "
        "WHERE s.signal_id = ? ORDER BY r.[priority]",
        (signal_id,),
    ).fetchall()
    return [row.code for row in rows]

def test_taken_signal_is_saved_with_its_values(bot_conn):
    """Save a taken buy with every value, taken = 1, no skip reason and the model columns left empty"""
    strategy_id = add_strategy(bot_conn)

    signal_id = insert_signal(bot_conn, **signal_values(strategy_id))

    row = saved_signal(bot_conn, signal_id)
    assert (row.side, row.time_frame, row.holding_type, row.ticker, row.strategy_id, row.quantity) == \
        ("buy", "15Min", "day", "AAPL", strategy_id, 5)
    assert (row.stop_price, row.target_price) == (Decimal("9.8"), Decimal("10.4"))
    assert (row.reason, row.strategy_version, row.generated_at, row.source) == \
        ("breakout", "1.0.0", datetime(2026, 11, 27, 15, 0), "live")
    assert (row.git_commit, row.market_data_plan, row.data_feed) == ("a" * 40, "delayed", "sip")
    assert (row.taken, row.primary_skip_reason_id, row.model_version, row.probability) == (True, None, None, None)
    assert saved_skip_codes(bot_conn, signal_id) == []

def test_skipped_signal_is_saved_with_every_skip_reason(bot_conn):
    """Save a skipped buy with taken = 0, quantity 0, the first code as primary and one row per code"""
    strategy_id = add_strategy(bot_conn)
    values = signal_values(strategy_id, quantity=0, skip_reasons=("budget_exhausted", "stale_price"))

    signal_id = insert_signal(bot_conn, **values)

    row = saved_signal(bot_conn, signal_id)
    primary = bot_conn.execute("SELECT code FROM skip_reasons WHERE skip_reason_id = ?",
                               (row.primary_skip_reason_id,)).fetchone()
    assert (row.taken, row.quantity, primary.code) == (False, 0, "budget_exhausted")
    assert saved_skip_codes(bot_conn, signal_id) == ["budget_exhausted", "stale_price"]

def test_signal_at_its_length_limits_reads_back_unchanged(bot_conn):
    """Prove Signal's length limits fit the real columns, so a limit raised without a migration fails here"""
    strategy_id = add_strategy(bot_conn)
    ticker, reason, version = "T" * TICKER_LENGTH, "é" * REASON_LENGTH, "9" * VERSION_LENGTH

    signal_id = insert_signal(bot_conn, **signal_values(strategy_id, ticker=ticker, reason=reason,
                                                         strategy_version=version))

    row = saved_signal(bot_conn, signal_id)
    assert (row.ticker, row.reason, row.strategy_version) == (ticker, reason, version)

@pytest.mark.parametrize("quantity, skip_reasons, message", [
    (0, ("no_such_code",), "Unknown skip code 'no_such_code'"),
    (5, ("shadow",), "quantity 5 with skip reasons"),
    (0, (), "quantity 0 with no skip reasons"),
])
def test_bad_call_is_refused_and_saves_nothing(bot_conn, quantity, skip_reasons, message):
    """Refuse an unknown skip code or a quantity that contradicts the skip reasons, before saving anything"""
    strategy_id = add_strategy(bot_conn)
    values = signal_values(strategy_id, ticker="NEWT", quantity=quantity, skip_reasons=skip_reasons)

    with pytest.raises(ValueError, match=message):
        insert_signal(bot_conn, **values)

    signals = bot_conn.execute("SELECT COUNT(signal_id) FROM signals WHERE strategy_id = ?",
                               (strategy_id,)).fetchone()[0]
    tickers = bot_conn.execute("SELECT COUNT(ticker_id) FROM tickers WHERE ticker = 'NEWT'").fetchone()[0]
    assert (signals, tickers) == (0, 0)

def test_saving_a_signal_leaves_the_commit_to_the_caller(bot_conn):
    """Never commit, so the signal, its risk decision and its order review commit together"""
    counter = CommitCounter(bot_conn)
    values = signal_values(add_strategy(bot_conn), quantity=0, skip_reasons=("shadow",))

    insert_signal(counter, **values)

    assert counter.commits == 0

def test_features_are_saved_in_one_statement(bot_conn):
    """Save every feature in one round trip, since the order waits for this save"""
    signal_id = insert_signal(bot_conn, **signal_values(add_strategy(bot_conn)))
    counting = CountingConnection(bot_conn)

    saved = insert_signal_features(counting, signal_id, {f"f_{i}": float(i) for i in range(20)})

    rows = bot_conn.execute("SELECT COUNT(feature_id) FROM signal_features WHERE signal_id = ?",
                            (signal_id,)).fetchone()[0]
    assert (saved, rows, counting.statements) == (20, 20, 1)

def test_more_features_than_one_statement_holds_are_all_saved(bot_conn):
    """Split past SQL Server's 2100 parameters a statement instead of failing the signal"""
    signal_id = insert_signal(bot_conn, **signal_values(add_strategy(bot_conn)))

    insert_signal_features(bot_conn, signal_id, {f"f_{i}": float(i) for i in range(800)})

    assert bot_conn.execute("SELECT COUNT(feature_id) FROM signal_features WHERE signal_id = ?",
                            (signal_id,)).fetchone()[0] == 800
