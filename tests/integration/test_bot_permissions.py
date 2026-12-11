"""
test_bot_permissions.py
Integration tests of what bot_role may and may not change
"""

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from label_samples import add_shadow_buy, add_strategy

def test_bot_conn_runs_as_bot_role(bot_conn):
    """Run bot_conn as the bot's user"""
    assert bot_conn.execute("SELECT USER_NAME()").fetchone()[0] == "test_bot"

def test_bot_conn_cannot_update_strategies(bot_conn):
    """Refuse the bot an update of strategies"""
    with pytest.raises(pyodbc.ProgrammingError, match="permission"):
        bot_conn.execute("UPDATE strategies SET mode = 'off' WHERE 1 = 0")

def test_bot_can_update_is_active(bot_conn):
    """Let the bot update a ticker's is_active"""
    bot_conn.execute("UPDATE tickers SET is_active = 0 WHERE 1 = 0")

def test_bot_cannot_update_fill_override(bot_conn):
    """Refuse the bot an update of fill_override"""
    with pytest.raises(pyodbc.ProgrammingError, match="permission"):
        bot_conn.execute("UPDATE tickers SET fill_override = 0 WHERE 1 = 0")

@pytest.mark.parametrize("column, value", [("quantity", 0), ("taken", 0), ("side", "'sell'"), ("model_version", "'x'")])
def test_bot_cannot_rewrite_a_saved_signal(bot_conn, column, value):
    """Refuse an update of any signal column but the labels: a saved decision is never rewritten (015)"""
    with pytest.raises(pyodbc.ProgrammingError, match="permission"):
        bot_conn.execute(f"UPDATE signals SET {column} = {value} WHERE 1 = 0")

def test_bot_can_write_a_signals_simulated_label(bot_conn):
    """Let the shadow labeler write label_pnl, label_source, label_version and label_status"""
    bot_conn.execute("UPDATE signals SET label_pnl = 1, label_source = 'simulated', label_version = '1.0.0' "
                     "WHERE 1 = 0")
    bot_conn.execute("UPDATE signals SET label_status = 'skipped' WHERE 1 = 0")

def test_a_signal_cant_be_both_labeled_and_given_up(bot_conn):
    """Refuse a label_status on a labeled signal: a signal is labeled, skipped or given up, never two (015)"""
    signal_id = add_shadow_buy(bot_conn, add_strategy(bot_conn, mode="shadow"))
    with pytest.raises(pyodbc.IntegrityError, match="CHECK"):
        bot_conn.execute("UPDATE signals SET label_pnl = 1, label_status = 'given_up' WHERE signal_id = ?", signal_id)

