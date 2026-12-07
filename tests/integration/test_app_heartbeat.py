"""
test_app_heartbeat.py
Integration tests for the bot's heartbeat job (6.5 D2, D4): a health_status row every tick with that tick's cycle,
failed saves and a filling database alerted on change, and the nightly archive (D3)
"""

#Standard Library
from datetime import datetime, timezone
from decimal import Decimal

#Local Imports
from app.jobs import tick
from app_samples import Connector, CycleRecorder, HealthReaderFake, at, bot_state, criticals, services
from cycle_samples import Notes
from monitoring import CycleReport
from storage.health import insert_health_status

REPORT = CycleReport(seconds=4.21, tickers_checked=10, tickers_bad=1, errors=2, api_calls=7)

def beats(conn) -> list:
    """Every saved heartbeat as (recorded_at, cpu_pct, cycle_seconds, tickers_checked, tickers_bad, api_calls,
    errors, db_used_mb), oldest first"""
    return [tuple(row) for row in conn.execute(
        "SELECT recorded_at, cpu_pct, cycle_seconds, tickers_checked, tickers_bad, api_calls, errors, db_used_mb "
        "FROM health_status ORDER BY health_status_id").fetchall()]

def test_tick_with_a_cycle_saves_a_heartbeat_with_that_cycle(bot_conn):
    """Save one heartbeat at the tick's time with the readings and the cycle's length, tickers and errors"""
    state = bot_state()

    tick(state, services(bot_conn, cycle=CycleRecorder(report=REPORT)), at("10:00"))

    assert beats(bot_conn) == [(datetime(2026, 11, 25, 15, 0), Decimal("12.50"), Decimal("4.21"), 10, 1, 31, 2,
                                120)]

def test_tick_without_a_cycle_saves_a_heartbeat_with_no_cycle_values(bot_conn):
    """Beat while the market is closed too, with empty cycle columns and 0 errors, never reusing an older cycle"""
    state, run = bot_state(), services(bot_conn, cycle=CycleRecorder(report=REPORT))

    for minute in ("08:00", "15:59", "16:01"):
        tick(state, run, at(minute))

    assert [row[2:5] + row[6:7] for row in beats(bot_conn)] == [(None, None, None, 0), (Decimal("4.21"), 10, 1, 2),
                                                                 (None, None, None, 0)]

def write_alerts(notes: Notes) -> list:
    """Every critical message about failing saves"""
    return [message for message in criticals(notes) if "saves" in message]

def test_failing_save_is_alerted_once_and_its_recovery_once(bot_conn):
    """Alert critical when a save starts failing, stay quiet while it keeps failing, and alert when it works again"""
    notes, state = Notes(), bot_state()
    run = services(bot_conn, notes=notes, cycle=CycleRecorder(failed_writes=[{"orders"}, {"orders"}, set()]))

    for minute in ("10:00", "10:01", "10:02"):
        tick(state, run, at(minute))

    assert write_alerts(notes) == ["Buys blocked: `orders` saves are failing; exits still run.",
                                   "`orders` saves work again; they no longer block buys."]

def test_each_failing_save_is_alerted_on_its_own(bot_conn):
    """Alert each name that starts failing, and recover only the one that works again"""
    notes, state = Notes(), bot_state()
    run = services(bot_conn, notes=notes,
                   cycle=CycleRecorder(failed_writes=[{"signals"}, {"signals", "orders"}, {"orders"}]))

    for minute in ("10:00", "10:01", "10:02"):
        tick(state, run, at(minute))

    assert write_alerts(notes) == ["Buys blocked: `signals` saves are failing; exits still run.",
                                   "Buys blocked: `orders` saves are failing; exits still run.",
                                   "`signals` saves work again; they no longer block buys."]

def test_failing_order_answer_save_says_what_clears_it(bot_conn):
    """Say in the alert that Alpaca may hold an order the database doesn't show, that only an order saved in full
    clears "order_answers" (the probe never does), and to check Alpaca before a restart, which forgets a close in
    progress"""
    notes, state = Notes(), bot_state()
    run = services(bot_conn, notes=notes, cycle=CycleRecorder(failed_writes=[{"order_answers"}]))

    tick(state, run, at("10:00"))

    assert write_alerts(notes) == ["Buys blocked: `order_answers` saves are failing; exits still run. Alpaca may "
                                   "hold an order the database doesn't show in full; buys stay blocked until an "
                                   "order saves in full. Check Alpaca before restarting: a restart clears this but "
                                   "forgets a close in progress."]

def test_failing_save_is_alerted_even_when_the_heartbeat_cant_be_saved(bot_conn):
    """Alert a failing save although the heartbeat itself fails (the database may be the problem)"""
    notes, state = Notes(), bot_state(health_reader=BrokenReader())
    run = services(bot_conn, notes=notes, cycle=CycleRecorder(failed_writes=[{"orders"}]))

    tick(state, run, at("10:00"))

    assert write_alerts(notes) == ["Buys blocked: `orders` saves are failing; exits still run."]
    assert any(message.startswith("Couldn't save the heartbeat") for message in criticals(notes))

def cycle_that_marks_then_raises(inputs, state):
    """Stands in for a cycle whose orders save fails and that then raises"""
    state.failed_writes.add("orders")
    raise RuntimeError("cycle bug")

def test_failing_save_is_alerted_when_the_cycle_then_raises(bot_conn):
    """Alert a save the cycle marked failing even when the cycle raised afterwards"""
    notes, state = Notes(), bot_state()

    tick(state, services(bot_conn, notes=notes, cycle=cycle_that_marks_then_raises), at("10:00"))

    assert write_alerts(notes) == ["Buys blocked: `orders` saves are failing; exits still run."]

class BrokenReader:
    """A health reader whose read always raises"""

    def read(self, conn, clients):
        raise RuntimeError("reader broke")

def healths(notes: Notes) -> list:
    """Every health message sent"""
    return [message for kind, message in notes.sent if kind == "health"]

def test_filling_database_is_alerted_once_and_its_recovery_once(bot_conn):
    """Alert health once at or above DB_FULL_ALERT_PCT, stay quiet while it stays there, and alert when it's below"""
    notes = Notes()
    state = bot_state(health_reader=HealthReaderFake(sizes=[(1700, 2048), (1800, 2048), (1500, 2048)]),
                      DB_FULL_ALERT_PCT=80)

    for minute in ("08:00", "08:01", "08:02"):
        tick(state, services(bot_conn, notes=notes), at(minute))

    assert healths(notes) == ["Database 83% full (1700 of 2048 MB); the alert is at 80%.",
                              "Database back under 75% full (1500 of 2048 MB)."]

def test_database_alert_clears_only_under_db_full_clear_pct(bot_conn):
    """Stay quiet while the size hovers between DB_FULL_CLEAR_PCT and DB_FULL_ALERT_PCT, and clear under the first"""
    notes = Notes()
    sizes = [(1700, 2048), (1600, 2048), (1650, 2048), (1600, 2048), (1500, 2048)]
    state = bot_state(health_reader=HealthReaderFake(sizes=sizes), DB_FULL_ALERT_PCT=80, DB_FULL_CLEAR_PCT=75)

    for minute in ("08:00", "08:01", "08:02", "08:03", "08:04"):
        tick(state, services(bot_conn, notes=notes), at(minute))

    assert healths(notes) == ["Database 83% full (1700 of 2048 MB); the alert is at 80%.",
                              "Database back under 75% full (1500 of 2048 MB)."]

def test_unreadable_database_limit_neither_alerts_nor_clears_the_alert(bot_conn):
    """Leave the alert as it is when the limit can't be read (the laptop's SQL Express has none)"""
    notes = Notes()
    state = bot_state(health_reader=HealthReaderFake(sizes=[(100, None), (1700, 2048), (100, None), (1500, 2048)]),
                      DB_FULL_ALERT_PCT=80)

    for minute in ("08:00", "08:01", "08:02", "08:03"):
        tick(state, services(bot_conn, notes=notes), at(minute))

    assert healths(notes) == ["Database 83% full (1700 of 2048 MB); the alert is at 80%.",
                              "Database back under 75% full (1500 of 2048 MB)."]

class FailsOnce(HealthReaderFake):
    """A health reader whose first read raises, as when the database blips during a heartbeat"""

    def read(self, conn, clients):
        if not self.clients:
            self.clients.append("failed")
            raise RuntimeError("database blip")
        return super().read(conn, clients)

def test_cycle_waits_for_a_heartbeat_that_saves(bot_conn):
    """Keep a cycle's report when its heartbeat can't be saved, and save it with the next heartbeat"""
    state = bot_state(health_reader=FailsOnce())
    run = services(bot_conn, cycle=CycleRecorder(report=REPORT))

    tick(state, run, at("10:00"))
    tick(state, run, at("16:01"))

    assert [row[2:5] for row in beats(bot_conn)] == [(Decimal("4.21"), 10, 1)]

def test_heartbeat_queries_wait_at_most_health_query_seconds(bot_conn):
    """Give the heartbeat's connection a query timeout, so a lock on health_status can't hold up the tick"""
    connector = Connector(bot_conn)

    tick(bot_state(HEALTH_QUERY_SECONDS=7), services(bot_conn, connect=connector), at("08:00"))

    assert connector.conn.timeout == 7

def raw_beat(conn, recorded_at: datetime):
    """Save one heartbeat at a UTC time, as an earlier run would have"""
    insert_health_status(conn, {"process": "bot", "recorded_at": recorded_at.replace(tzinfo=timezone.utc),
                                "cpu_pct": None, "memory_pct": None, "disk_pct": None, "cycle_seconds": None,
                                "tickers_checked": None, "tickers_bad": None, "api_calls": 0,
                                "rate_limit_remaining": None, "errors": 0, "db_used_mb": None, "db_max_mb": None})

def hours(conn) -> list:
    """Every archived hour's start, oldest first"""
    return [row.hour_start for row in conn.execute("SELECT hour_start FROM health_status_hourly "
                                                   "ORDER BY hour_start").fetchall()]

def raw_times(conn) -> list:
    """Every raw heartbeat's time, oldest first"""
    return [row.recorded_at for row in conn.execute("SELECT recorded_at FROM health_status "
                                                    "ORDER BY recorded_at").fetchall()]

def test_nightly_job_archives_finished_hours_and_deletes_old_raw_rows(bot_conn):
    """At HEALTH_ROLLUP_TIME, roll every finished hour up and delete archived raw rows older than HEALTH_RAW_DAYS"""
    raw_beat(bot_conn, datetime(2026, 11, 5, 10, 0))
    raw_beat(bot_conn, datetime(2026, 11, 24, 15, 0))
    state = bot_state(HEALTH_ROLLUP_TIME="02:00", HEALTH_RAW_DAYS=14)

    tick(state, services(bot_conn), at("02:00"))

    assert hours(bot_conn) == [datetime(2026, 11, 5, 10, 0), datetime(2026, 11, 24, 15, 0)]
    assert raw_times(bot_conn) == [datetime(2026, 11, 24, 15, 0), datetime(2026, 11, 25, 7, 0)]

def test_nightly_job_runs_once_a_day(bot_conn):
    """Archive once on the day's first tick from HEALTH_ROLLUP_TIME, not on every tick after it: the 01:59 tick's
    heartbeat (06:59 UTC, the hour before the 02:00 run) stays unarchived at 03:05"""
    raw_beat(bot_conn, datetime(2026, 11, 25, 5, 30))
    state, run = bot_state(HEALTH_ROLLUP_TIME="02:00"), services(bot_conn)
    tick(state, run, at("01:59"))
    tick(state, run, at("02:00"))

    tick(state, run, at("03:05"))

    assert hours(bot_conn) == [datetime(2026, 11, 25, 5, 0)]

def test_nightly_job_follows_new_york_time_in_summer(bot_conn):
    """Archive from HEALTH_ROLLUP_TIME New York time in summer too (02:00 EDT is 06:00 UTC), not before it"""
    raw_beat(bot_conn, datetime(2026, 7, 14, 15, 0))
    state, run = bot_state(HEALTH_ROLLUP_TIME="02:00"), services(bot_conn)

    tick(state, run, datetime(2026, 7, 15, 5, 59, tzinfo=timezone.utc))
    before = hours(bot_conn)
    tick(state, run, datetime(2026, 7, 15, 6, 0, tzinfo=timezone.utc))

    assert (before, hours(bot_conn)) == ([], [datetime(2026, 7, 14, 15, 0)])

def test_heartbeat_logs_the_cycles_own_alpaca_calls(bot_conn, caplog):
    """Log the cycle's length, tickers, errors and its own Alpaca calls (the row saves the last minute's calls)"""
    caplog.set_level("INFO", logger="health")

    tick(bot_state(), services(bot_conn, cycle=CycleRecorder(report=REPORT)), at("10:00"))

    assert "Cycle took 4.21s: 10 tickers (1 bad), 2 errors, 7 Alpaca calls" in caplog.text
