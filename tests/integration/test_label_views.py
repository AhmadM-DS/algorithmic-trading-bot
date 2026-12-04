"""
test_label_views.py
Integration tests for the label views: actual and simulated labels, the wide training table and the missing rates
"""

#Standard Library
from decimal import Decimal

#Local Imports
from label_samples import add_position, add_shadow_buy, add_signal, add_strategy, set_label
from ml import FEATURE_NAMES, FEATURE_VERSION

def labels(conn) -> dict:
    """Return {signal_id: (label_pnl, label, label_source, label_version)} from v_signal_labels"""
    rows = conn.execute("SELECT signal_id, label_pnl, label, label_source, label_version "
                        "FROM v_signal_labels").fetchall()
    return {row.signal_id: (row.label_pnl, row.label, row.label_source, row.label_version) for row in rows}

def test_closed_live_buy_is_labeled_from_its_positions_result(bot_conn):
    """Prove a live buy whose position closed gets its realized P/L as an actual label: 1 for a win, 0 otherwise"""
    strategy = add_strategy(bot_conn)
    win, loss, flat = (add_signal(bot_conn, strategy, ticker=t) for t in ("AAPL", "MSFT", "NVDA"))
    add_position(bot_conn, strategy, win, realized_pnl="12.5000", ticker="AAPL")
    add_position(bot_conn, strategy, loss, realized_pnl="-4.2500", ticker="MSFT")
    add_position(bot_conn, strategy, flat, realized_pnl="0", ticker="NVDA")

    assert labels(bot_conn) == {win: (Decimal("12.5000"), 1, "actual", None),
                                loss: (Decimal("-4.2500"), 0, "actual", None),
                                flat: (Decimal("0.0000"), 0, "actual", None)}

def test_open_position_unfilled_buy_and_sell_have_no_label(bot_conn):
    """Prove a position still open (after a partial exit too), a buy that never filled and a sell get no label"""
    strategy = add_strategy(bot_conn)
    held = add_signal(bot_conn, strategy)
    add_position(bot_conn, strategy, held, realized_pnl=None)
    add_signal(bot_conn, strategy, ticker="MSFT", skip_reasons=("max_positions",))
    add_signal(bot_conn, strategy, side="sell")

    assert labels(bot_conn) == {}

def test_shadow_buy_shows_its_simulated_label_once_the_labeler_wrote_it(bot_conn):
    """Prove a shadow buy is labeled only after the labeler wrote it, with its source and version"""
    strategy = add_strategy(bot_conn, mode="shadow")
    labeled, waiting = add_shadow_buy(bot_conn, strategy), add_shadow_buy(bot_conn, strategy, ticker="MSFT")
    set_label(bot_conn, labeled, "-6.0600")

    assert labels(bot_conn) == {labeled: (Decimal("-6.0600"), 0, "simulated", "1.0.0")}
    assert waiting not in labels(bot_conn)

TRAINING_COLUMNS = {"signal_id", "generated_at", "strategy_id", "ticker_id", "side", "time_frame", "holding_type",
                    "strategy_version", "feature_version", "model_version", "probability", "taken", "skip_reason",
                    "label_pnl", "label", "label_source", "label_version", "label_status"}
"""Every column of v_training_signals that isn't a feature"""

def test_training_view_has_one_column_per_feature_name(bot_conn):
    """Prove v_training_signals' feature columns are exactly FEATURE_NAMES, so a feature change can't drift from it"""
    cursor = bot_conn.execute("SELECT TOP 0 * FROM v_training_signals")
    columns = {column[0] for column in cursor.description}

    assert columns - TRAINING_COLUMNS == set(FEATURE_NAMES)
    assert TRAINING_COLUMNS <= columns

def test_training_view_has_one_row_per_signal_with_its_features_and_label(bot_conn):
    """Prove each signal is one row: its saved features as columns (missing = NULL) and its label beside them"""
    strategy = add_strategy(bot_conn, mode="shadow")
    signal_id = add_shadow_buy(bot_conn, strategy, features={"entry_price": 100.0, "reward_to_risk": 2.0,
                                                             "strategy.ema_20": 99.5})
    set_label(bot_conn, signal_id, "11.9400")
    row = bot_conn.execute("SELECT * FROM v_training_signals WHERE signal_id = ?", signal_id).fetchall()

    assert len(row) == 1
    assert (row[0].entry_price, row[0].reward_to_risk, row[0].gap) == (100.0, 2.0, None)
    assert (row[0].skip_reason, row[0].label_pnl, row[0].label, row[0].label_source) == (
        "shadow", Decimal("11.9400"), 1, "simulated")

def missing_rates(conn) -> dict:
    """Return {name: (signals, saved, missing_rate)} for FEATURE_VERSION from v_feature_missing_rates"""
    rows = conn.execute("SELECT [name], signals, saved, missing_rate FROM v_feature_missing_rates "
                        "WHERE feature_version = ?", FEATURE_VERSION).fetchall()
    return {row.name: (row.signals, row.saved, row.missing_rate) for row in rows}

def test_missing_rate_view_lists_every_feature_of_the_version(bot_conn):
    """Prove v_feature_missing_rates names exactly FEATURE_NAMES for FEATURE_VERSION, even with no signals"""
    assert set(missing_rates(bot_conn)) == set(FEATURE_NAMES)

def test_missing_rate_counts_a_feature_that_is_never_saved(bot_conn):
    """Prove a feature saved on one of two signals is half missing, and one never saved is fully missing"""
    strategy = add_strategy(bot_conn)
    add_signal(bot_conn, strategy, features={"gap": 0.01, "entry_price": 100.0})
    add_signal(bot_conn, strategy, ticker="MSFT", features={"entry_price": 50.0})
    add_signal(bot_conn, strategy, ticker="NVDA", feature_version=None)
    rates = missing_rates(bot_conn)

    assert (rates["gap"], rates["entry_price"], rates["weekday"]) == ((2, 1, 0.5), (2, 2, 0.0), (2, 0, 1.0))
