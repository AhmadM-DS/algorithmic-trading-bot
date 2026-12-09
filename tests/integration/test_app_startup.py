"""
test_app_startup.py
Integration tests for starting and stopping a process: the startup record, settings and routing problems, the
startup steps in order, and the clean stop
"""

#Standard Library
from datetime import timedelta

#Third Party Libraries
import pyodbc

#Local Imports
from app.environment import Environment
from app.loop import StopFlag
from app.startup import CRASH_DETAILS_CHARS, Reporter, report_crash, run_bot, run_startup, start_process, stop_process
from app_samples import Connector, CycleRecorder, at, bot_state, criticals, events, lifecycle, routines, services
from config.constants import DISCORD_ROUTES
from cycle_samples import Notes
from fills import catch_up
from fills.handler import Alert
import logger
from monitoring import HealthReading
from storage.events import insert_bot_event
from storage.health import insert_health_status

DOWN = pyodbc.OperationalError("08001", "TCP Provider: No connection could be made")
PROD_PAPER = Environment(name="prod", trading_mode="paper", settings_file=".env")
DEV = Environment(name="dev", trading_mode="paper", settings_file=".env.dev")

class Configure:
    """Stands in for notifications.configure: records its call and returns the given problems"""

    def __init__(self, problems=()):
        self.problems = list(problems)
        self.calls = []

    def __call__(self, environment, token, routes, *, process):
        self.calls.append((environment, token, routes is DISCORD_ROUTES, process))
        return list(self.problems)

def start(conn, *, raw=None, configure=None, notes=None, connect=None, extra_problems=(), start_monitor=None):
    """Call start_process for the bot with fakes"""
    return start_process("bot", PROD_PAPER, token="token", git_commit="c" * 40,
                         connect=connect or Connector(conn), notify=(notes or Notes()).send, raw=raw,
                         extra_problems=extra_problems, configure=configure or Configure(),
                         start_monitor=start_monitor or (lambda process: f"reader for {process}"))

def test_start_records_the_process_environment_and_commit(bot_conn):
    """Save one bot_started row naming the process, environment and commit, and configure notifications for it"""
    configure, notes = Configure(), Notes()

    settings, reader = start(bot_conn, configure=configure, notes=notes)

    assert lifecycle(bot_conn, "bot_started") == [("bot", "c" * 40, "started on prod (paper)")]
    assert (configure.calls, reader, criticals(notes)) == ([("paper", "token", True, "bot")], "reader for bot", [])
    assert routines(notes) == ["Noctis bot started: PAPER · prod · data plan delayed · commit cccccccccccc · "
                               "restart: first start."]
    assert lifecycle(bot_conn, "restart_reason") == [("bot", None, "first start")]
    assert settings.cycle_seconds > 0

def test_settings_problems_are_recorded_and_alerted_once(bot_conn):
    """Save each settings problem in bot_events and send them in one critical alert; the bot runs on"""
    notes = Notes()
    raw = {"BUY_ORDER": "bogus", "STRATEGY_PRIORITY": [], "MARKET_DATA_PLAN": "delayed", "CYCLE_SECONDS": 0,
           "PREMARKET_JOB_TIME": "09:00", "NOTIFY_FAILED_REPORT_TIME": "16:30", "OVERRUN_ALERT_COUNT": 3,
           "CALENDAR_MARGIN_DAYS": 10, "ENTRY_MODEL": "pass_all", "HEALTH_ROLLUP_TIME": "02:00",
           "HEALTH_RAW_DAYS": 14, "DB_FULL_ALERT_PCT": 80, "DB_FULL_CLEAR_PCT": 75,
           "HEALTH_QUERY_SECONDS": 10, "ORDERS_PROBE_SECONDS": 5, "DIGEST_MINUTES": 60,
           "SUMMARY_LATEST_TIME": "18:00", "SCREEN_RUN_MINUTES": (0, 15), "SCREEN_RETRY_MINUTES": 15,
           "SCREENER_MAX_SECONDS": 30, "SCREENER_VERSION": "1.0.0"}

    settings, _ = start(bot_conn, raw=raw, notes=notes, extra_problems=["Strategy class Broken couldn't be built"])

    assert (settings.buy_order, settings.cycle_seconds) == ("strategy_priority", 60)
    assert [process for process, _, _ in lifecycle(bot_conn, "settings_problem")] == ["bot"] * 3
    [alert] = criticals(notes)
    assert alert.count("\n- ") == 3 and "BUY_ORDER 'bogus'" in alert and "Broken" in alert

def test_routing_problems_are_recorded_and_alerted_with_the_setting_problems(bot_conn):
    """Save each Discord routing problem in bot_events and list it in the one startup alert, after the settings"""
    notes = Notes()

    start(bot_conn, configure=Configure(["paper: unknown kind 'x'"]), notes=notes,
          extra_problems=["Strategy class Broken couldn't be built"])

    assert lifecycle(bot_conn, "notifications_problem") == [("bot", None, "paper: unknown kind 'x'")]
    assert criticals(notes) == ["Startup found problems; bad settings use safe values and bad Discord routes are "
                                "skipped:\n- Strategy class Broken couldn't be built\n- Discord routing: paper: unknown "
                                "kind 'x'"]

def test_start_with_the_database_down_alerts_and_carries_on(bot_conn):
    """Alert that the startup couldn't be recorded and still return the settings and the reader"""
    notes = Notes()

    settings, reader = start(bot_conn, notes=notes, connect=Connector(bot_conn, errors=[DOWN]))

    assert (settings is not None, reader) == (True, "reader for bot")
    assert len(criticals(notes)) == 1 and "bot_events" in criticals(notes)[0]

def test_health_reader_that_fails_to_start_gives_empty_readings_and_is_alerted(bot_conn, caplog):
    """Return a reader whose readings are all empty, so heartbeats still prove the process runs; log and alert why"""
    notes = Notes()

    def broken(process):
        raise ValueError("no disk")

    _, reader = start(bot_conn, start_monitor=broken, notes=notes)

    assert reader.read(bot_conn, ()) == HealthReading(process="bot", cpu_pct=None, memory_pct=None, disk_pct=None,
                                                      api_calls=0, rate_limit_remaining=None, db_used_mb=None,
                                                      db_max_mb=None)
    assert "no disk" in caplog.text
    assert healths(notes) == ["The bot health reader couldn't start (ValueError: no disk); heartbeats are saved "
                              "without readings until it restarts."]

def test_startup_settles_orders_then_catches_up_fills(bot_conn):
    """Settle stuck orders before the fill catch-up, both with the broker, and send the catch-up's alerts"""
    calls, notes = [], Notes()

    def catch_up(conn, broker, now):
        calls.append("catch_up")
        return type("Result", (), {"alerts": [Alert("critical", "missed fill")]})()

    run = services(bot_conn, notes=notes, settle=lambda conn, broker, now: calls.append("settle") or [],
                   catch_up=catch_up)

    run_startup(bot_state(), run, at("09:00"))

    assert calls == ["settle", "catch_up"]
    assert criticals(notes) == ["missed fill"]

def test_failed_startup_step_is_alerted_recorded_and_the_next_still_runs(bot_conn):
    """Alert and record a settle that fails, and still run the catch-up"""
    calls, notes = [], Notes()

    def settle(conn, broker, now):
        raise RuntimeError("boom")

    run = services(bot_conn, notes=notes, settle=settle, catch_up=lambda conn, broker, now: calls.append(1))

    run_startup(bot_state(), run, at("09:00"))

    assert calls == [1]
    assert criticals(notes)[0].startswith("Couldn't settle stuck orders at startup: RuntimeError: boom")
    assert events(bot_conn, "startup_step_failed")[0].startswith("settle:")

def test_bot_runs_startup_then_ticks_until_stopped_and_records_the_stop(bot_conn):
    """Run the startup steps, tick at once, and on a stop request finish, save bot_stopped and say so (the first
    tick's audit job settles again before its audit)"""
    order, notes, cycle, stop = [], Notes(), CycleRecorder(), StopFlag()
    clock = [at("10:00:10")]

    def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)
        stop.request("SIGTERM")

    run = services(bot_conn, notes=notes, cycle=cycle, settle=lambda conn, broker, now: order.append("settle") or [])
    settings = bot_state().settings

    state = run_bot(run, settings, stop=stop, now=lambda: clock[0], sleep=sleep, install=lambda flag: None)

    assert (order, len(cycle.inputs), sorted(state.runnable)) == (["settle", "settle"], 1, ["buyer"])
    assert lifecycle(bot_conn, "bot_stopped") == [("bot", None, "SIGTERM")]
    assert routines(notes)[-1] == "Noctis bot stopped (SIGTERM)."

def test_stop_during_startup_skips_the_loop(bot_conn):
    """Run no tick when the stop came during the startup steps, and still record the stop"""
    stop, cycle = StopFlag(), CycleRecorder()
    run = services(bot_conn, cycle=cycle, settle=lambda conn, broker, now: stop.request("SIGINT") or [])

    run_bot(run, bot_state().settings, stop=stop, now=lambda: at("10:00"), sleep=lambda seconds: None,
            install=lambda flag: None)

    assert (cycle.inputs, events(bot_conn, "bot_stopped")) == ([], ["SIGINT"])

class ManualFillBroker:
    """Stands in for AlpacaBroker in the real catch-up: one filled buy Alpaca has that the database doesn't"""

    def get_fill_activities(self, since):
        return [{"id": "20261125093104000::fill-manual-1", "activity_type": "FILL",
                 "transaction_time": "2026-11-25T14:31:04.000000Z", "type": "fill", "price": "5.01", "qty": "10",
                 "side": "buy", "symbol": "AAPL", "leaves_qty": "0", "order_id": "manual-order-1", "cum_qty": "10",
                 "order_status": "filled"}]

    def get_order(self, alpaca_order_id):
        return None

def test_startup_catch_up_records_a_manual_fill_with_the_real_catch_up(bot_conn):
    """Record a manual buy found at startup through the real catch-up, with no failure alert (it takes naive UTC)"""
    notes = Notes()
    run = services(bot_conn, notes=notes, broker=ManualFillBroker(), catch_up=catch_up)

    run_startup(bot_state(), run, at("10:00"))

    rows = bot_conn.execute("SELECT s.strategy, p.[status], p.entry_quantity FROM positions p "
                            "JOIN strategies s ON s.strategy_id = p.strategy_id").fetchall()
    assert [tuple(row) for row in rows] == [("manual", "open", 10)]
    assert not any(message.startswith("Couldn't") for message in criticals(notes))

def test_failed_catch_up_is_alerted_and_recorded(bot_conn):
    """Alert and record a startup catch-up that fails; the bot still starts"""
    notes = Notes()

    def catch_up_fails(conn, broker, now):
        raise RuntimeError("no answer")

    run_startup(bot_state(), services(bot_conn, notes=notes, catch_up=catch_up_fails), at("09:00"))

    assert criticals(notes)[0].startswith("Couldn't catch up on missed fills at startup: RuntimeError: no answer")
    assert events(bot_conn, "startup_step_failed")[0].startswith("catch_up:")

def test_configure_that_raises_is_recorded_and_the_start_goes_on(bot_conn):
    """Record a notifications.configure that raises as a notifications_problem, and still start the reader"""
    def broken(environment, token, routes, *, process):
        raise RuntimeError("bad routes")

    notes = Notes()

    _, reader = start(bot_conn, configure=broken, notes=notes)

    assert events(bot_conn, "notifications_problem") == ["notifications.configure failed: RuntimeError: bad routes"]
    assert reader == "reader for bot"
    assert "Discord routing: notifications.configure failed: RuntimeError: bad routes" in criticals(notes)[0]

def test_fill_stream_starts_under_its_own_process_name(bot_conn):
    """Configure notifications for the fill stream and record its start under its own name"""
    configure, notes = Configure(), Notes()

    start_process("fill_stream", PROD_PAPER, token=None, git_commit="d" * 40, connect=Connector(bot_conn),
                  notify=notes.send, configure=configure, start_monitor=lambda process: None)

    assert configure.calls == [("paper", None, True, "fill_stream")]
    assert lifecycle(bot_conn, "bot_started") == [("fill_stream", "d" * 40, "started on prod (paper)")]

def test_bot_ticks_on_the_cycle_seconds_it_was_started_with(bot_conn):
    """Tick on 30-second boundaries when CYCLE_SECONDS is 30, and send the loop's alerts through notify"""
    cycle, stop, notes = CycleRecorder(), StopFlag(), Notes()
    clock = [at("10:00:10")]

    def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)
        if len(cycle.inputs) == 2:
            stop.request("SIGTERM")

    def slow_cycle(inputs, state):
        cycle(inputs, state)
        clock[0] += timedelta(seconds=40)

    settings = bot_state(CYCLE_SECONDS=30, OVERRUN_ALERT_COUNT=1).settings
    run_bot(services(bot_conn, cycle=slow_cycle, notes=notes), settings, stop=stop, now=lambda: clock[0],
            sleep=sleep, install=lambda flag: None)

    assert [inputs.now for inputs in cycle.inputs] == [at("10:00:10"), at("10:01:00")]
    assert any(message.startswith("Cycles ran over CYCLE_SECONDS (30 s)") for message in criticals(notes))

def test_dev_start_posts_to_the_dev_discord_environment(bot_conn):
    """Configure notifications for Discord's dev channels and name dev (paper) in the startup row"""
    configure = Configure()

    start_process("bot", DEV, token="token", git_commit="e" * 40, connect=Connector(bot_conn), notify=Notes().send,
                  configure=configure, start_monitor=lambda process: None)

    assert configure.calls == [("dev", "token", True, "bot")]
    assert lifecycle(bot_conn, "bot_started") == [("bot", "e" * 40, "started on dev (paper)")]

def test_start_with_an_unknown_commit_saves_no_commit(bot_conn):
    """Save the start with no commit when git couldn't say which one runs"""

    start_process("bot", DEV, token="token", git_commit="unknown", connect=Connector(bot_conn), notify=Notes().send,
                  configure=Configure(), start_monitor=lambda process: None)

    assert lifecycle(bot_conn, "bot_started") == [("bot", None, "started on dev (paper)")]

def test_stop_before_the_services_exist_is_recorded(bot_conn):
    """Save bot_stopped and say so when the bot stops while it waits for its Alpaca keys"""
    notes = Notes()

    stop_process(Reporter(connect=Connector(bot_conn), notify=notes.send), "bot", "SIGINT")

    assert lifecycle(bot_conn, "bot_stopped") == [("bot", None, "SIGINT")]
    assert routines(notes) == ["Noctis bot stopped (SIGINT)."]

def healths(notes: Notes) -> list:
    """Every health message sent"""
    return [message for kind, message in notes.sent if kind == "health"]

def test_crash_before_the_restart_is_saved_and_sent_to_health(bot_conn):
    """Save the restart reason and send a crash to health as well as routine"""
    insert_bot_event(bot_conn, "bot_started", "started on prod (paper)", process="bot", git_commit="c" * 40)
    insert_bot_event(bot_conn, "bot_crashed", "RuntimeError: boom", process="bot")
    notes = Notes()

    start(bot_conn, notes=notes)

    assert lifecycle(bot_conn, "restart_reason") == [("bot", None, "crash: RuntimeError: boom")]
    assert healths(notes) == ["Noctis bot restart: crash: RuntimeError: boom."]
    assert routines(notes)[0].endswith("restart: crash: RuntimeError: boom.")

def test_clean_stop_before_the_restart_isnt_sent_to_health(bot_conn):
    """Send a clean stop only in the routine message"""
    insert_bot_event(bot_conn, "bot_started", "started on prod (paper)", process="bot", git_commit="c" * 40)
    insert_bot_event(bot_conn, "bot_stopped", "SIGINT", process="bot")
    notes = Notes()

    start(bot_conn, notes=notes)

    assert healths(notes) == []
    assert routines(notes)[0].endswith("restart: clean stop (SIGINT).")

def test_restart_with_no_stop_record_names_the_last_heartbeat(bot_conn):
    """Send an unknown restart to health with the process's last heartbeat in New York time"""
    insert_bot_event(bot_conn, "bot_started", "started on prod (paper)", process="bot", git_commit="c" * 40)
    insert_health_status(bot_conn, {"process": "bot", "recorded_at": at("10:31").replace(second=0),
                                    "cpu_pct": None, "memory_pct": None, "disk_pct": None, "cycle_seconds": None,
                                    "tickers_checked": None, "tickers_bad": None, "api_calls": 0,
                                    "rate_limit_remaining": None, "errors": 0, "db_used_mb": None,
                                    "db_max_mb": None})
    notes = Notes()

    start(bot_conn, notes=notes)

    assert healths(notes) == ["Noctis bot restart: unknown: no stop record (killed, power loss or sleep), last "
                              "heartbeat Wed Nov 25 10:31 ET."]

def test_crash_is_saved_in_bot_events(bot_conn):
    """Save a bot_crashed row with the process and the error, so the next start can say why it restarted"""

    report_crash("bot", RuntimeError("bad key"), notify=lambda message: None, connect=Connector(bot_conn),
                 entered=lambda: True)

    assert lifecycle(bot_conn, "bot_crashed") == [("bot", None, "RuntimeError: bad key")]

def test_crash_details_are_masked_before_they_are_cut(bot_conn):
    """Mask a secret in the error before cutting the details to CRASH_DETAILS_CHARS, so no part of it is saved"""
    secret = "s3cret-token-abcdef"
    logger.mask(secret)
    prefix = "RuntimeError: "
    error = RuntimeError("x" * (CRASH_DETAILS_CHARS - len(prefix) - 5) + secret)

    report_crash("bot", error, notify=lambda message: None, connect=Connector(bot_conn), entered=lambda: True)

    saved = events(bot_conn, "bot_crashed")[0]
    assert len(saved) <= CRASH_DETAILS_CHARS and secret[:5] not in saved
