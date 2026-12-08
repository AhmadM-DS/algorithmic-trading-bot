"""
test_app_modes.py
Integration tests for the mode-change job (MON-13, 6.5b D6): a starting row per strategy without a message, one row
and one routine message per change, nothing repeated after a restart, a change made while the bot was down found
"""

#Local Imports
from app.jobs import tick
from app_samples import Connector, at, bot_state, criticals, events, routines, services
from conftest import TEST_BOT_USER
from cycle_samples import Notes
from digest_samples import SpyConnector, recorded
from storage.events import insert_bot_event

def switch(conn, strategy: str, mode: str):
    """Change a strategy's mode the way the owner does: as the admin (the bot's role may not), then back to the bot"""
    conn.execute("REVERT;")
    conn.execute("UPDATE strategies SET mode = ? WHERE strategy = ?", (mode, strategy))
    conn.execute(f"EXECUTE AS USER = '{TEST_BOT_USER}';")

def mode_messages(notes: Notes) -> list:
    """Every routine message about a mode change"""
    return [message for message in routines(notes) if "switched" in message]

def test_first_tick_saves_each_strategys_mode_without_a_message(bot_conn):
    """Save a starting mode_changed row for every strategy and send no mode message"""
    notes = Notes()

    tick(bot_state(), services(bot_conn, notes=notes), at("09:00"))

    assert "buyer: none -> shadow" in events(bot_conn, "mode_changed")
    assert mode_messages(notes) == []

def test_mode_change_is_saved_and_said_once(bot_conn):
    """Save one row and send one routine message when the owner switches a strategy to live, then stay quiet"""
    notes, state = Notes(), bot_state()
    run = services(bot_conn, notes=notes)
    tick(state, run, at("09:00"))
    switch(bot_conn, "buyer", "live")

    for minute in ("09:01", "09:02"):
        tick(state, run, at(minute))

    assert events(bot_conn, "mode_changed")[-1] == "buyer: shadow -> live"
    assert mode_messages(notes) == ["Strategy buyer switched from shadow to live."]

def test_restart_doesnt_repeat_a_saved_change(bot_conn):
    """Send nothing after a restart when every mode matches its last saved row"""
    notes = Notes()
    tick(bot_state(), services(bot_conn, notes=notes), at("09:00"))
    switch(bot_conn, "buyer", "live")
    tick(bot_state(), services(bot_conn, notes=notes), at("09:01"))

    tick(bot_state(), services(bot_conn, notes=notes), at("09:02"))

    assert mode_messages(notes) == ["Strategy buyer switched from shadow to live."]

def test_switch_back_is_said_each_time(bot_conn):
    """Save and say each switch: shadow to live and back to shadow"""
    notes, state = Notes(), bot_state()
    run = services(bot_conn, notes=notes)
    tick(state, run, at("09:00"))

    for minute, mode in (("09:01", "live"), ("09:02", "shadow")):
        switch(bot_conn, "buyer", mode)
        tick(state, run, at(minute))

    assert mode_messages(notes) == ["Strategy buyer switched from shadow to live.",
                                    "Strategy buyer switched from live to shadow."]

def test_failed_save_says_nothing_and_the_next_tick_says_it_once(bot_conn):
    """Send no mode message when its row can't be saved, and send it once the save works"""
    notes, state = Notes(), bot_state()
    tick(state, services(bot_conn, notes=notes), at("09:00"))
    switch(bot_conn, "buyer", "live")

    tick(state, services(bot_conn, notes=notes, connect=recorded(bot_conn, [], fail_on="buyer:")), at("09:01"))
    first = mode_messages(notes)
    for minute in ("09:02", "09:03"):
        tick(state, services(bot_conn, notes=notes), at(minute))

    assert (first, mode_messages(notes)) == ([], ["Strategy buyer switched from shadow to live."])

def test_unreadable_saved_mode_is_said_as_unknown_once(bot_conn):
    """Announce a strategy whose last saved row can't be read as switched from unknown, so a real change isn't
    saved quietly as a first load, and save a readable row"""
    notes, state = Notes(), bot_state()
    tick(state, services(bot_conn, notes=notes), at("09:00"))
    buyer = bot_conn.execute("SELECT strategy_id FROM strategies WHERE strategy = 'buyer'").fetchone()[0]
    insert_bot_event(bot_conn, "mode_changed", "garbled", buyer)
    switch(bot_conn, "buyer", "live")

    for minute in ("09:01", "09:02"):
        tick(bot_state(), services(bot_conn, notes=notes), at(minute))

    assert mode_messages(notes) == ["Strategy buyer switched from unknown to live."]
    assert events(bot_conn, "mode_changed")[-1] == "buyer: unknown -> live"

def test_modes_queries_wait_at_most_health_query_seconds(bot_conn):
    """Give the mode check's connection a query timeout, so a lock can't hold up the next cycle"""
    spy = SpyConnector(bot_conn)

    tick(bot_state(HEALTH_QUERY_SECONDS=7), services(bot_conn, connect=spy), at("09:00"))

    assert {conn.timeout for conn in spy.reading("mode_changed")} == {7}

def test_failed_modes_job_alerts_health_not_critical(bot_conn):
    """Alert a failed mode check on health: it blocks no sell (6.5b D3)"""
    notes = Notes()

    tick(bot_state(), services(bot_conn, notes=notes, connect=recorded(bot_conn, [], fail_on="buyer:")), at("09:00"))

    assert [message for message in criticals(notes) if "strategy modes" in message] == []
    assert any("strategy modes" in message for kind, message in notes.sent if kind == "health")
