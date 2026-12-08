"""
test_app_digests.py
Integration tests for the hourly digests job (6.5b D2, D4, D7): one trades and one shadowing message per asset each
window, a digest_sent row saved before they go out, nothing sent twice after a restart, missed hours caught up
"""

#Standard Library
from datetime import timedelta

#Third Party Libraries
import pyodbc

#Local Imports
from app.jobs import tick
from app_samples import Connector, at, bot_state, criticals, events, services, warnings
from cycle_samples import CycleConnection, Notes
from engine_samples import Buyer
from digest_samples import (TEN, RecordedNotes, SpyConnector, add_fill, add_skipped_signal, committed_before_sent,
                            recorded)
from monitoring import digests_sent
from storage.events import insert_bot_event

def buyer_id(conn) -> int:
    """The test strategy's id (registered by the first tick)"""
    return conn.execute("SELECT strategy_id FROM strategies WHERE strategy = 'buyer'").fetchone()[0]

def digests(notes: Notes) -> list:
    """Every (kind, message, asset) sent to a trades or shadowing channel"""
    return [sent for sent in notes.routed if sent[0] in ("trades", "shadowing")]

def started(conn, notes: Notes, time: str):
    """Load the strategies with one tick before the open, then forget that tick's messages; returns the state"""
    state = bot_state()
    tick(state, services(conn, notes=notes), at(time))
    notes.sent.clear()
    notes.routed.clear()
    return state

def test_window_with_fills_and_shadow_signals_sends_both_digests_and_saves_them(bot_conn):
    """At 10:00 send the 09:30-10:00 trades and shadowing digests to the day channels and save one digest_sent row
    per kind"""
    notes = Notes()
    state = started(bot_conn, notes, "09:00")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    add_skipped_signal(bot_conn, buyer_id(bot_conn), "shadow", TEN - timedelta(minutes=5))

    tick(state, services(bot_conn, notes=notes), at("10:00"))

    assert digests(notes) == [("trades", "Trades 09:30-10:00 ET\nbuyer: 1 buy, 0 sells, 1 open", "day"),
                              ("shadowing", "Shadow signals 09:30-10:00 ET\nbuyer: 1 buy, 0 sells", "day")]
    assert events(bot_conn, "digest_sent") == ["trades 2026-11-25 09:30-10:00 ET: day",
                                               "shadowing 2026-11-25 09:30-10:00 ET: day"]

def test_digest_goes_out_once_per_window(bot_conn):
    """Send nothing more on the ticks before the next boundary"""
    notes = Notes()
    state = started(bot_conn, notes, "09:00")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    run = services(bot_conn, notes=notes)

    for minute in ("10:00", "10:01", "10:59"):
        tick(state, run, at(minute))

    assert len(digests(notes)) == 1

def test_quiet_window_sends_nothing_and_saves_nothing(bot_conn):
    """Post nothing and save no row for a window with no fills or untaken signals (6.5b D2)"""
    notes = Notes()
    state = started(bot_conn, notes, "09:00")

    tick(state, services(bot_conn, notes=notes), at("10:00"))

    assert (digests(notes), events(bot_conn, "digest_sent")) == ([], [])

def test_restart_doesnt_send_a_digest_again(bot_conn):
    """After a restart in the same window, read the saved row and send nothing again"""
    notes = Notes()
    state = started(bot_conn, notes, "09:00")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    tick(state, services(bot_conn, notes=notes), at("10:00"))

    restarted = bot_state()
    tick(restarted, services(bot_conn, notes=notes), at("10:30"))

    assert len(digests(notes)) == 1

def test_restart_catches_up_missed_hours_in_one_message(bot_conn):
    """After a restart at 13:05 whose last digest ended at 10:00, send one 10:00-13:00 digest (6.5b D2)"""
    notes = Notes()
    started(bot_conn, notes, "09:00")
    insert_bot_event(bot_conn, "digest_sent", "trades 2026-11-25 09:30-10:00 ET: day")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN + timedelta(minutes=30))
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN + timedelta(hours=2, minutes=30), ticker="MSFT")

    tick(bot_state(), services(bot_conn, notes=notes), at("13:05"))

    assert digests(notes) == [("trades", "Trades 10:00-13:00 ET\nbuyer: 2 buys, 0 sells, 2 open", "day")]

def test_digest_from_an_earlier_day_is_not_caught_up(bot_conn):
    """Start at today's open when the last digest saved is yesterday's"""
    notes = Notes()
    started(bot_conn, notes, "09:00")
    insert_bot_event(bot_conn, "digest_sent", "trades 2026-11-24 15:00-16:00 ET: day")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))

    tick(bot_state(), services(bot_conn, notes=notes), at("10:00"))

    assert [message.split("\n")[0] for _, message, _ in digests(notes)] == ["Trades 09:30-10:00 ET"]

def test_failed_save_sends_nothing_and_the_next_tick_sends_it(bot_conn):
    """Send no digest when its digest_sent row can't be saved (alerted as a failed job), and send it on the next
    tick once the save works"""
    notes = Notes()
    state = started(bot_conn, notes, "09:00")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    broken = Connector(bot_conn)
    broken.conn = CycleConnection(bot_conn, sql="INSERT INTO bot_events", error=pyodbc.OperationalError("down"))

    tick(state, services(bot_conn, notes=notes, connect=broken), at("10:00"))
    failed = (digests(notes), [message for message in warnings(notes) if "hourly digests" in message])
    tick(state, services(bot_conn, notes=notes), at("10:01"))

    assert failed[0] == [] and len(failed[1]) == 1
    assert len(digests(notes)) == 1

def test_rejected_signal_alone_sends_a_trades_digest(bot_conn):
    """Count a buy risk turned down in the trades digest, with no fills that hour (6.5b D3)"""
    notes = Notes()
    state = started(bot_conn, notes, "09:00")
    add_skipped_signal(bot_conn, buyer_id(bot_conn), "max_positions", TEN - timedelta(minutes=10))

    tick(state, services(bot_conn, notes=notes), at("10:00"))

    assert digests(notes) == [("trades", "Trades 09:30-10:00 ET\nNot taken: buyer: 1 max_positions", "day")]

class RaisingOn(Notes):
    """A sender that raises for one asset's message, as a broken sender might"""

    def __init__(self, asset: str):
        super().__init__()
        self.asset = asset

    def send(self, kind, message, asset=None):
        if asset == self.asset:
            raise RuntimeError("sender broke")
        return super().send(kind, message, asset)

def test_sender_failing_on_one_asset_still_sends_the_others(bot_conn):
    """Send the swing digest when the day digest's send raises (6.5b, failure checklist 1)"""
    notes = RaisingOn("day")
    state = started(bot_conn, notes, "09:00")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=5), holding_type="swing", ticker="MSFT")

    tick(state, services(bot_conn, notes=notes), at("10:00"))

    assert [(kind, asset) for kind, _, asset in digests(notes)] == [("trades", "swing")]

def test_bug_in_one_kind_still_sends_the_other_and_is_retried_alone(bot_conn, monkeypatch):
    """Send the shadowing digest when the trades digest hits a bug (alerted as a failed job), and send only the
    trades digest once the bug is gone"""
    import monitoring.digests
    notes = Notes()
    state = started(bot_conn, notes, "09:00")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    add_skipped_signal(bot_conn, buyer_id(bot_conn), "shadow", TEN - timedelta(minutes=5))
    with monkeypatch.context() as patch:
        patch.setattr(monitoring.digests, "fill_counts", lambda *args: 1 / 0)
        tick(state, services(bot_conn, notes=notes), at("10:00"))
    first = ([kind for kind, _, _ in digests(notes)], [message[:31] for message in warnings(notes)
                                                       if message.startswith("Couldn't send the hourly")])

    tick(state, services(bot_conn, notes=notes), at("10:01"))

    assert first == (["shadowing"], ["Couldn't send the hourly digest"])
    assert [kind for kind, _, _ in digests(notes)] == ["shadowing", "trades"]

def test_digest_row_is_committed_before_its_message_goes_out(bot_conn):
    """Save and commit each kind's digest_sent row before sending its message (6.5b D2)"""
    log = []
    notes = RecordedNotes(log)
    state = started(bot_conn, notes, "09:00")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    add_skipped_signal(bot_conn, buyer_id(bot_conn), "shadow", TEN - timedelta(minutes=5))

    tick(state, services(bot_conn, notes=notes, connect=recorded(bot_conn, log)), at("10:00"))

    assert committed_before_sent(log, "trades", "trades 2026-11-25")
    assert committed_before_sent(log, "shadowing", "shadowing 2026-11-25")

def test_digest_saved_before_another_kinds_save_failed_isnt_sent_again(bot_conn):
    """Send the trades digest whose row was saved, hold the shadowing one whose save failed, and on the next tick
    send only the shadowing digest (6.5b D2)"""
    notes = Notes()
    state = started(bot_conn, notes, "09:00")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    add_skipped_signal(bot_conn, buyer_id(bot_conn), "shadow", TEN - timedelta(minutes=5))

    tick(state, services(bot_conn, notes=notes, connect=recorded(bot_conn, [], fail_on="shadowing")), at("10:00"))
    first = [kind for kind, _, _ in digests(notes)]
    tick(state, services(bot_conn, notes=notes), at("10:01"))

    assert (first, [kind for kind, _, _ in digests(notes)]) == (["trades"], ["trades", "shadowing"])

def test_unreadable_saved_digest_is_logged_and_left_out(bot_conn, caplog):
    """Leave out a kind whose last digest_sent detail can't be read, with a warning naming it"""
    insert_bot_event(bot_conn, "digest_sent", "trades garbled")

    sent = digests_sent(bot_conn)

    assert sent == {}
    assert any("trades garbled" in record.getMessage() for record in caplog.records if record.levelname == "WARNING")

def test_failed_digests_job_alerts_health_not_critical(bot_conn):
    """Alert a failed digests job on health: a missing digest blocks no sell (6.5b D3)"""
    notes = Notes()
    state = started(bot_conn, notes, "09:00")
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    broken = Connector(bot_conn)
    broken.conn = CycleConnection(bot_conn, sql="INSERT INTO bot_events", error=pyodbc.OperationalError("down"))

    tick(state, services(bot_conn, notes=notes, connect=broken), at("10:00"))

    assert [message for message in criticals(notes) if "digests" in message] == []

def test_digests_queries_wait_at_most_health_query_seconds(bot_conn):
    """Give the digests' connection a query timeout, so a slow query can't hold up the next cycle"""
    notes = Notes()
    state = started(bot_conn, notes, "09:00")
    state.settings = bot_state(HEALTH_QUERY_SECONDS=7).settings
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    spy = SpyConnector(bot_conn)
    run = services(bot_conn, notes=notes, connect=spy)

    for minute in ("09:45", "09:46", "09:59", "10:00", "10:01"):
        tick(state, run, at(minute))

    assert [conn.timeout for conn in spy.reading("trades")] == [7]

class OptionBuyer(Buyer):
    """Test-only strategy: Buyer trading options"""
    NAME = "option_buyer"
    ASSET_CLASS = "option"

def test_loaded_option_strategys_digest_goes_to_the_options_channel(bot_conn, monkeypatch):
    """Route a loaded option strategy's fills to options and the stock strategy's to its holding type, each in its
    own message (6.5b D7, routing.feed)"""
    monkeypatch.setattr("strategies.base.ENABLED_ASSET_CLASSES", ["stock", "option"])
    notes, state = Notes(), bot_state()
    run = services(bot_conn, notes=notes, strategies=[Buyer(), OptionBuyer()])
    tick(state, run, at("09:00"))
    option_id = bot_conn.execute("SELECT strategy_id FROM strategies WHERE strategy = 'option_buyer'").fetchone()[0]
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN - timedelta(minutes=10))
    add_fill(bot_conn, option_id, "buy", TEN - timedelta(minutes=5), ticker="MSFT")

    tick(state, run, at("10:00"))

    trades = [(asset, message.split("\n")[1]) for kind, message, asset in digests(notes) if kind == "trades"]
    assert trades == [("day", "buyer: 1 buy, 0 sells, 1 open"), ("options", "option_buyer: 1 buy, 0 sells, 1 open")]
