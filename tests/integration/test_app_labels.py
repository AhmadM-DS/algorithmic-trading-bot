"""
test_app_labels.py
Integration tests for the shadow labeler's job and the model in the app: when the labeler runs, what it's given,
how an outage is retried, and that every cycle gets the entry model built at startup
"""

#Standard Library
from datetime import timedelta

#Local Imports
from app.jobs import tick
import pyodbc

from app_samples import (Connector, CycleRecorder, Recorder, at, bot_state, criticals, label_recorder, services,
                         warnings)
from config.constants import AUDIT_RETRY_MINUTES
from cycle_samples import Notes
from engine_samples import Buyer, ny
from labels import LabelRun
from ml import PassAll
from storage.labels import ShadowBuy

def label_times(label: Recorder) -> list:
    """The now of each labeler run"""
    return [call["now"] for call in label.calls]

def test_labeler_runs_on_the_first_tick_and_once_at_the_audit_time(bot_conn):
    """Prove the labeler runs once at startup and once after the close, at the audit time"""
    label = label_recorder()
    run, state = services(bot_conn, label=label), bot_state()

    for text in ("08:00", "12:00", "16:14", "16:15", "16:30"):
        tick(state, run, at(text))

    assert label_times(label) == [at("08:00"), at("16:15")]

def test_labeler_runs_after_the_audit(bot_conn):
    """Prove the day's audit (and its fill catch-up) comes before the labeler"""
    order = []
    run = services(bot_conn, label=label_recorder(order), audit=Recorder("audit", (), order))

    tick(bot_state(), run, at("16:15"))

    assert order == ["audit", "labels"]

def test_labeler_gets_the_data_client_calendar_profile_and_strategies(bot_conn):
    """Prove the labeler is given the data client, calendar and plan's profile, and each loaded strategy's asset
    class"""
    label = label_recorder()
    run, state = services(bot_conn, label=label), bot_state(MARKET_DATA_PLAN="live")

    tick(state, run, at("08:00"))
    tick(state, run, at("16:15"))

    first, _ = label.calls
    assert (first["data_client"], first["calendar"], first["profile"]) == (run.data_client, state.calendar,
                                                                           state.settings.profile)
    assert first["asset_classes"] == {Buyer.NAME: "stock"}

def test_labeler_outage_alerts_once_and_is_retried_after_the_retry_minutes(bot_conn):
    """Prove a failed run alerts once (and its recovery) on health, isn't tried on every tick, and runs again after
    AUDIT_RETRY_MINUTES"""
    notes, failures = Notes(), [ConnectionError("no route to Alpaca")]

    def label(conn, data_client, calendar, now, **kwargs):
        if failures:
            raise failures.pop()
        return LabelRun()

    calls = Recorder("labels", ("conn", "data_client", "calendar", "now"))
    run, state = services(bot_conn, notes=notes, label=lambda *a, **k: calls(*a, **k) or label(*a, **k)), bot_state()
    first = at("16:15")

    tick(state, run, first)
    tick(state, run, first + timedelta(minutes=1))
    tick(state, run, first + timedelta(minutes=AUDIT_RETRY_MINUTES))

    assert label_times(calls) == [first, first + timedelta(minutes=AUDIT_RETRY_MINUTES)]
    assert len([message for message in warnings(notes) if "labeler" in message.lower()]) == 2
    assert [message for message in criticals(notes) if "label" in message.lower()] == []

def test_every_cycle_gets_the_entry_model_built_at_startup(bot_conn):
    """Prove the cycle's inputs carry the one entry model the startup check built"""
    cycle = CycleRecorder()
    run, state = services(bot_conn, cycle=cycle), bot_state()

    tick(state, run, at("10:00"))
    tick(state, run, at("10:01"))

    assert [type(inputs.entry_model) for inputs in cycle.inputs] == [PassAll, PassAll]
    assert cycle.inputs[0].entry_model is cycle.inputs[1].entry_model is state.settings.entry_model

def test_labeler_waits_for_the_market_to_close(bot_conn):
    """Prove a startup or a retry during market hours doesn't run the labeler (it could delay the cycle and the
    end-of-day close); it runs once the market is closed"""
    label = label_recorder()
    run, state = services(bot_conn, label=label), bot_state()

    for text in ("09:30", "12:00", "15:59"):
        tick(state, run, at(text))
    tick(state, run, at("16:01"))

    assert label_times(label) == [at("16:01")]

def test_labeler_waits_for_the_strategies_to_load(bot_conn):
    """Prove the labeler doesn't run while the strategies can't load (every buy's asset class would be unknown, so
    old buys would be given up), and runs once they load"""
    label = label_recorder()
    down = pyodbc.OperationalError("08001", "TCP Provider: No connection could be made")
    run, state = services(bot_conn, label=label, connect=Connector(bot_conn, errors=[down])), bot_state()

    tick(state, run, at("08:00"))
    tick(state, run, at("08:01"))

    assert label_times(label) == [at("08:01")]

def failing_run(*signal_ids) -> LabelRun:
    """A LabelRun whose buys all failed with one ValueError"""
    buys = [ShadowBuy(signal_id, 1, "buyer", "AAPL", "day", at("10:15"), 98.0, 104.0, 3) for signal_id in signal_ids]
    return LabelRun(errors=len(buys), failures={"ValueError": [(buy, ValueError("bad candle")) for buy in buys]})

def test_label_failures_are_alerted_by_the_job_once_per_cause_and_once_when_gone(bot_conn):
    """Prove the job sends the labeler's failure alert to health (it only lowers data quality, 6.5b D3) once while
    the cause lasts, and once when it's gone"""
    notes = Notes()
    label = label_recorder(results=[failing_run(7, 8), failing_run(7), LabelRun()])
    run, state = services(bot_conn, notes=notes, label=label), bot_state()

    for text in ("2026-11-23 08:00", "2026-11-23 16:15", "2026-11-24 16:15"):
        tick(state, run, ny(text).to_pydatetime())

    alerts = [message for message in warnings(notes) if "shadow" in message.lower()]
    assert len(alerts) == 2 and "7 (buyer AAPL), 8 (buyer AAPL)" in alerts[0] and "work again" in alerts[1]
