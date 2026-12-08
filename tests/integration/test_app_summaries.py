"""
test_app_summaries.py
Integration tests for the daily summaries job (6.5b D2, D5): sent after the close once today's audit and labeler
finished, late with a note at SUMMARY_LATEST_TIME, once a day even across a restart
"""

#Standard Library
from datetime import time, timedelta

#Local Imports
from app.jobs import tick
from app_samples import CALENDAR, at, audit_recorder, bot_state, events, services
from cycle_samples import Notes
from digest_samples import TEN, RecordedNotes, SpyConnector, add_fill, committed_before_sent, recorded
from monitoring import send_summaries, summaries_sent
from storage.events import insert_bot_event

def buyer_id(conn) -> int:
    """The test strategy's id (registered by the first tick)"""
    return conn.execute("SELECT strategy_id FROM strategies WHERE strategy = 'buyer'").fetchone()[0]

def summaries(notes: Notes) -> list:
    """(kind, its lines, asset) of every summary sent"""
    return [(kind, message.split("\n"), asset) for kind, message, asset in notes.routed
            if kind in ("summary_trades", "summary_shadow")]

class FailingAudit:
    """Stands in for audit.catch_up_audits and always raises, so today's audit never finishes"""

    def __call__(self, *args, **kwargs):
        raise RuntimeError("audit broke")

def test_both_summaries_go_out_once_the_audit_and_labeler_finished(bot_conn):
    """At the audit time (16:15) the audit and labeler run, then both summaries go to the day channels and each is
    saved in bot_events"""
    notes, state = Notes(), bot_state()
    tick(state, services(bot_conn, notes=notes), at("09:00"))
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN)

    tick(state, services(bot_conn, notes=notes), at("16:15"))

    [(trades, trade_lines, trades_asset), shadow] = summaries(notes)
    assert (trades, trade_lines[:2], trades_asset) == (
        "summary_trades", ["Daily summary 2026-11-25", "buyer: 1 buy, 0 sells; 0 closed, 0 won; P/L 0.00"], "day")
    assert shadow == ("summary_shadow", ["Shadow summary 2026-11-25", "No shadow buys today."], "day")
    assert events(bot_conn, "digest_sent")[-2:] == ["summary_trades 2026-11-25: day", "summary_shadow 2026-11-25: day"]

def test_no_summary_before_the_close(bot_conn):
    """Send no summary at 15:59"""
    notes, state = Notes(), bot_state()
    run = services(bot_conn, notes=notes)

    for minute in ("09:00", "15:59"):
        tick(state, run, at(minute))

    assert summaries(notes) == []

def test_summaries_go_out_once_even_after_a_restart(bot_conn):
    """Send nothing more on later ticks or after a restart the same evening"""
    notes, state = Notes(), bot_state()
    run = services(bot_conn, notes=notes)
    for minute in ("09:00", "16:15", "16:16"):
        tick(state, run, at(minute))

    tick(bot_state(), services(bot_conn, notes=notes), at("19:00"))

    assert [kind for kind, *_ in summaries(notes)] == ["summary_trades", "summary_shadow"]

def test_trades_summary_waits_for_the_audit_then_goes_out_late(bot_conn):
    """Hold the trades summary while today's audit fails, and send it at SUMMARY_LATEST_TIME saying the numbers may
    change; the shadow summary goes out once the labeler ran"""
    notes, state = Notes(), bot_state()
    run = services(bot_conn, notes=notes, audit=audit_recorder())
    tick(state, run, at("09:00"))
    broken = services(bot_conn, notes=notes, audit=FailingAudit())

    tick(state, broken, at("16:15"))
    early = [kind for kind, *_ in summaries(notes)]
    tick(state, broken, at("18:00"))

    assert early == ["summary_shadow"]
    kind, lines, asset = summaries(notes)[-1]
    assert (kind, lines[-1], asset) == ("summary_trades", "Audit not finished; numbers may change.", "day")

def test_summary_row_is_committed_before_its_message_goes_out(bot_conn):
    """Save and commit each summary's row before sending it (6.5b D2)"""
    log = []
    notes, state = RecordedNotes(log), bot_state()
    tick(state, services(bot_conn, notes=notes), at("09:00"))

    tick(state, services(bot_conn, notes=notes, connect=recorded(bot_conn, log)), at("16:15"))

    assert committed_before_sent(log, "summary_trades", "summary_trades 2026-11-25")
    assert committed_before_sent(log, "summary_shadow", "summary_shadow 2026-11-25")

def test_summary_saved_before_the_others_save_failed_isnt_sent_again(bot_conn):
    """Send the trades summary whose row was saved, hold the shadow one whose save failed (alerted as a failed job),
    and on the next tick send only the shadow summary (6.5b D2)"""
    notes, state = Notes(), bot_state()
    tick(state, services(bot_conn, notes=notes), at("09:00"))

    tick(state, services(bot_conn, notes=notes, connect=recorded(bot_conn, [], fail_on="summary_shadow")),
         at("16:15"))
    first = [kind for kind, *_ in summaries(notes)]
    tick(state, services(bot_conn, notes=notes), at("16:16"))

    assert first == ["summary_trades"]
    assert [kind for kind, *_ in summaries(notes)] == ["summary_trades", "summary_shadow"]

def test_bug_in_the_trades_summary_still_sends_the_shadow_summary(bot_conn, monkeypatch):
    """Send the shadow summary when reading the trades summary hits a bug, and the trades summary alone once it's
    gone"""
    import monitoring.summaries
    notes, state = Notes(), bot_state()
    tick(state, services(bot_conn, notes=notes), at("09:00"))
    with monkeypatch.context() as patch:
        patch.setattr(monitoring.summaries, "day_results", lambda *args: 1 / 0)
        tick(state, services(bot_conn, notes=notes), at("16:15"))
    first = [kind for kind, *_ in summaries(notes)]

    tick(state, services(bot_conn, notes=notes), at("16:16"))

    assert (first, [kind for kind, *_ in summaries(notes)]) == (["summary_shadow"],
                                                                ["summary_shadow", "summary_trades"])

def test_day_with_no_strategy_and_nothing_to_say_saves_and_sends_nothing(bot_conn):
    """Save no summary row when no strategy is loaded and nothing happened: no message went out"""
    notes = Notes()

    send_summaries(bot_conn, CALENDAR, at("16:15"), {}, {"summary_trades": True, "summary_shadow": True},
                   time(18, 0), {}, set(), notes.send)

    assert (summaries(notes), events(bot_conn, "digest_sent")) == ([], [])

def test_unreadable_saved_summary_is_logged_and_left_out(bot_conn, caplog):
    """Leave out a kind whose last summary detail can't be read, with a warning naming it"""
    insert_bot_event(bot_conn, "digest_sent", "summary_trades garbled")

    sent = summaries_sent(bot_conn)

    assert sent == {}
    assert any("summary_trades garbled" in record.getMessage() for record in caplog.records
               if record.levelname == "WARNING")

def test_summaries_queries_wait_at_most_health_query_seconds(bot_conn):
    """Give the summaries' connection a query timeout, so a slow query can't hold up the tick"""
    state, spy = bot_state(HEALTH_QUERY_SECONDS=7), SpyConnector(bot_conn)
    run = services(bot_conn, connect=spy)

    for minute in ("08:00", "08:30", "12:00", "15:59", "16:15", "16:16", "16:17"):
        tick(state, run, at(minute))

    assert [conn.timeout for conn in spy.reading("summary_trades")] == [7]

def test_restart_after_the_close_sends_both_summaries_ready(bot_conn):
    """After a restart at 19:00 with no summary saved, the catch-up audit and labeler run first, so both summaries go
    out without a "not finished" note"""
    notes = Notes()

    tick(bot_state(), services(bot_conn, notes=notes), at("19:00"))

    sent = summaries(notes)
    assert [kind for kind, _, _ in sent] == ["summary_trades", "summary_shadow"]
    assert [line for _, lines, _ in sent for line in lines if "not finished" in line] == []

def test_summary_after_utc_midnight_keeps_the_new_york_day(bot_conn):
    """At 20:30 New York (01:30 UTC the next day) send the summary titled with the New York date, counting a fill
    made at 19:30 New York (00:30 UTC), and send nothing again after a restart at 22:00"""
    notes, state = Notes(), bot_state()
    tick(state, services(bot_conn, notes=notes), at("09:00"))
    add_fill(bot_conn, buyer_id(bot_conn), "buy", TEN + timedelta(hours=9, minutes=30))

    tick(state, services(bot_conn, notes=notes), at("20:30"))
    tick(bot_state(), services(bot_conn, notes=notes), at("22:00"))

    [(kind, lines, _), shadow] = summaries(notes)
    assert (kind, lines[:2]) == ("summary_trades", ["Daily summary 2026-11-25",
                                                    "buyer: 1 buy, 0 sells; 0 closed, 0 won; P/L 0.00"])
    assert shadow[1][0] == "Shadow summary 2026-11-25"
