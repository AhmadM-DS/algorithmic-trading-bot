"""
jobs.py
One tick of the bot (APP-3): load the strategies, keep the calendar and tradable tickers fresh, build the watchlist at
the open, run the trading cycle while the market is open, send the status messages, run the end-of-day audit and the
shadow labeler after startup and after the close, and remind about open audit failures; each job retried until it
works, alerted once when it breaks and once when it's back
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime, timedelta

#Local Imports
from app.clock import NEW_YORK, calendar_range, daily_due, ny_date
from app.settings_check import unknown_priority_names
from app.state import BotState, Services
from audit import BATCH_STOPPING_CAUSES, CALENDAR_TRADING_DAYS, audit_time
from config.constants import (AUDIT_QUIET_MINUTES_BEFORE_CLOSE, AUDIT_RETRY_MINUTES, CALENDAR_DAYS_AHEAD, MAX_TICKERS,
                              MIN_TRADES_FOR_POPULAR, SCREENER_SOURCE)
from data import is_market_open, session_times
from engine import CycleInputs
from execution import BrokerUnavailable
from labels import label_alerts
from logger import db_log, health_log, routine_log
from storage.connections import to_db_time
from storage.events import insert_bot_event
from strategies import load_strategies, skip_alert
from watchlist import Watchlist, build_watchlist, restore_watchlist, sync_tradable

JOB_FAILED = "job_failed"
JOB_RECOVERED = "job_recovered"

class OrdersStillStuck(Exception):
    """Settling left bot orders stuck, so the audit waits: their fills would be recorded as manual"""

@dataclass(frozen=True)
class Job:
    """One step of a tick: run(state, services, now) returns True when it did its work (False when not due), and
    raises when it couldn't"""
    key: str
    run: object
    broken: str
    next_step: str
    back: str

def with_connection(services: Services, action):
    """Open a connection, return action(conn), and close it; anything not committed is rolled back by the close

    Parameters:
        services (Services): Where the connection comes from
        action (callable): action(conn) -> result

    Returns:
        What action returned
    """
    conn = services.connect()
    try:
        return action(conn)
    finally:
        try:
            conn.close()
        except Exception as error:
            db_log.warning(f"Couldn't close a job's connection: {type(error).__name__}: {error}")

def record_event(services: Services, event_type: str, details: str) -> bool:
    """Save one bot_events row on its own connection; a failure (the database may be the problem) is only logged

    Parameters:
        services (Services): Where the connection comes from
        event_type (str): What happened, e.g. "job_failed"
        details (str): A readable description

    Returns:
        True if the row was saved
    """
    def save(conn):
        insert_bot_event(conn, event_type, details)
        conn.commit()

    try:
        with_connection(services, save)
    except Exception as error:
        db_log.warning(f"Couldn't save bot_events {event_type} ({details}): {type(error).__name__}: {error}")
        return False
    return True

def _today_watchlist(state: BotState, now: datetime) -> Watchlist:
    """Return today's watchlist, or an empty one when it isn't built yet today (never an earlier day's)"""
    return state.watchlist if state.watchlist_day == ny_date(now) else Watchlist()

def _load_strategies(state: BotState, services: Services, now: datetime) -> bool:
    """Load the strategies once (CFG-6 startup): register new ones, skip and alert the ones that can't run"""
    if state.runnable is not None:
        return False

    def load(conn):
        result = load_strategies(conn, services.strategies, state.settings.profile)
        conn.commit()
        return result

    runnable, skipped = with_connection(services, load)
    message = skip_alert(skipped)
    if message:
        services.notify("critical", message)
    unknown = unknown_priority_names(state.settings.strategy_priority, runnable)
    if unknown:
        health_log.info(f"STRATEGY_PRIORITY names no runnable strategy: {unknown}; they're ignored when ordering buys")
    state.runnable = runnable
    return True

def _calendar(state: BotState, services: Services, now: datetime) -> bool:
    """Fetch the trading calendar when there's none, and again at the premarket time each day (APP-13 range)"""
    today = ny_date(now)
    stale = state.calendar_day != today and daily_due(now, state.settings.premarket_job_time, state.calendar_day)
    if state.calendar is not None and not stale:
        return False
    start, end = calendar_range(today, services.strategies, state.settings.calendar_margin_days, CALENDAR_DAYS_AHEAD,
                                trading_days=CALENDAR_TRADING_DAYS)
    calendar = services.get_calendar(services.trading_client, start, end)
    if not calendar:
        raise ValueError(f"Alpaca returned no trading days between {start} and {end}")
    state.calendar, state.calendar_day = calendar, today
    return True

def _tradable(state: BotState, services: Services, now: datetime) -> bool:
    """Sync tickers.is_active with Alpaca's tradable list once a day from the premarket time"""
    if not daily_due(now, state.settings.premarket_job_time, state.done.get("tradable")):
        return False
    tradable = services.broker.get_tradable_tickers()
    with_connection(services, lambda conn: sync_tradable(conn, tradable, notify=services.notify))
    state.done["tradable"] = ny_date(now)
    return True

def _tradable_or_none(services: Services):
    """Return Alpaca's tradable list for the watchlist, or None (filter skipped) when Alpaca doesn't answer"""
    try:
        return services.broker.get_tradable_tickers()
    except BrokerUnavailable as error:
        health_log.warning(f"Watchlist built without Alpaca's tradable list: {error}")
        return None

def _watchlist(state: BotState, services: Services, now: datetime) -> bool:
    """Build today's watchlist on the first open tick: restored from what was saved today (after a restart), else
    screened and saved"""
    today = ny_date(now)
    if state.watchlist_day == today or not is_market_open(state.calendar, now):
        return False
    final = with_connection(services, lambda conn: restore_watchlist(conn, today, MIN_TRADES_FOR_POPULAR,
                                                                     MAX_TICKERS))
    if final is not None:
        heading = f"Watchlist restored after a restart ({today})"
    else:
        hits, tradable = services.screen(), _tradable_or_none(services)

        def build(conn):
            built = build_watchlist(conn, hits, today, SCREENER_SOURCE, MIN_TRADES_FOR_POPULAR, MAX_TICKERS,
                                    tradable)
            conn.commit()
            return built

        final = with_connection(services, build)
        heading = f"Watchlist for {today}"
    state.watchlist, state.watchlist_day = final, today
    services.notify("routine", f"{heading}: {len(final.tickers)} tickers: {', '.join(final.tickers) or 'none'}")
    return True

def _open_status(state: BotState, services: Services, now: datetime) -> bool:
    """Send the market-open message once, on the day's first open tick"""
    today = ny_date(now)
    if state.done.get("open_status") == today or not is_market_open(state.calendar, now):
        return False
    _, close = session_times(state.calendar, now)
    names = sorted(state.runnable or {})
    services.notify("routine", f"Market open: closes {close.astimezone(NEW_YORK):%H:%M} ET. {len(names)} "
                               f"strategies can run ({', '.join(names) or 'none'}); watchlist "
                               f"{len(_today_watchlist(state, now).tickers)} tickers.")
    state.done["open_status"] = today
    return True

def _cycle(state: BotState, services: Services, now: datetime) -> bool:
    """Run one trading cycle while the market is open, with the startup-checked settings"""
    if not is_market_open(state.calendar, now):
        return False
    settings = state.settings
    inputs = CycleInputs(trading_client=services.trading_client, data_client=services.data_client,
                         broker=services.broker, calendar=state.calendar, watchlist=_today_watchlist(state, now),
                         runnable=dict(state.runnable or {}), now=now, git_commit=services.git_commit,
                         profile=settings.profile, trading_mode=services.trading_mode, notify=services.notify,
                         connect=services.connect, retry=services.retry, buy_order=settings.buy_order,
                         strategy_priority=settings.strategy_priority, market_data_plan=settings.market_data_plan,
                         entry_model=settings.entry_model)
    services.cycle(inputs, state.cycle_state)
    return True

def _close_status(state: BotState, services: Services, now: datetime) -> bool:
    """Send the market-closed message once after the close, on a day the bot saw the market open"""
    today = ny_date(now)
    if state.open_day != today or state.done.get("close_status") == today:
        return False
    _, close = session_times(state.calendar, now)
    if close is None or now < close:
        return False
    services.notify("routine", f"Market closed at {close.astimezone(NEW_YORK):%H:%M} ET; trading cycles stop until "
                               "the next open.")
    state.done["close_status"] = today
    return True

def _failed_report(state: BotState, services: Services, now: datetime) -> bool:
    """Report the Discord messages that couldn't be sent, once a day at NOTIFY_FAILED_REPORT_TIME"""
    if not daily_due(now, state.settings.failed_report_time, state.done.get("failed_report")):
        return False
    services.report_failed()
    state.done["failed_report"] = ny_date(now)
    return True

def _critical(services: Services):
    """Return a one-argument sender of critical alerts"""
    return lambda message: services.notify("critical", message)

def _audit_due(state: BotState, now: datetime) -> bool:
    """Return True on the first tick since startup, once after today's audit time, and at the retry time after an
    outage; never from AUDIT_QUIET_MINUTES_BEFORE_CLOSE before a close until its audit time, so exits go out on time
    and the day's late fills are in"""
    _, close_at = session_times(state.calendar, now)
    ready_at = audit_time(state.calendar, now)
    if close_at is not None and close_at - timedelta(minutes=AUDIT_QUIET_MINUTES_BEFORE_CLOSE) <= now < ready_at:
        return False
    if state.audit_retry_at is not None:
        return now >= state.audit_retry_at
    if state.audit_ran_at is None:
        return True
    return ready_at is not None and state.audit_ran_at < ready_at <= now

def _audit(state: BotState, services: Services, now: datetime) -> bool:
    """Settle stuck orders and catch up missed fills, then audit every day that needs it; either failing skips it,
    and a batch Alpaca or the database stopped is tried again after AUDIT_RETRY_MINUTES"""
    if not _audit_due(state, now):
        return False
    state.audit_retry_at = now
    with_connection(services, lambda conn: services.settle(conn, services.broker, now))
    stuck = with_connection(services, lambda conn: services.unsettled(conn, now, stuck_seconds=0))
    if stuck:
        raise OrdersStillStuck(f"{len(stuck)} order(s) still unsettled ({', '.join(stuck)}), so the audit waits")
    result = with_connection(services, lambda conn: services.catch_up(conn, services.broker, to_db_time(now)))
    for kind, message, asset in getattr(result, "alerts", []):
        services.notify(kind, message, asset)
    reports = with_connection(services, lambda conn: services.audit(conn, services.broker, now, state.calendar,
                                                                    state.audit_watch, alert=_critical(services),
                                                                    notify=services.notify))
    if any(report.cause in BATCH_STOPPING_CAUSES for report in reports):
        state.audit_retry_at = now + timedelta(minutes=AUDIT_RETRY_MINUTES)
    else:
        state.audit_ran_at, state.audit_retry_at = now, None
    return True

def _labels_due(state: BotState, now: datetime) -> bool:
    """Return True on the first tick since startup, once after today's audit time, and at the retry time after a
    run that failed; never while the market is open (a long run would delay the cycle and its end-of-day close) or
    before the strategies load (every buy's asset class would be unknown)"""
    if state.runnable is None or is_market_open(state.calendar, now):
        return False
    if state.labels_retry_at is not None:
        return now >= state.labels_retry_at
    if state.labels_ran_at is None:
        return True
    ready_at = audit_time(state.calendar, now)
    return ready_at is not None and state.labels_ran_at < ready_at <= now

def _labels(state: BotState, services: Services, now: datetime) -> bool:
    """Label the shadow buys that have none yet (labels.label_shadow_buys); a run that fails is tried again after
    AUDIT_RETRY_MINUTES, not on every tick"""
    if not _labels_due(state, now):
        return False
    state.labels_retry_at = now + timedelta(minutes=AUDIT_RETRY_MINUTES)
    asset_classes = {name: strategy.ASSET_CLASS for name, strategy in state.runnable.items()}
    run = with_connection(services, lambda conn: services.label(conn, services.data_client, state.calendar, now,
                                                                profile=state.settings.profile,
                                                                asset_classes=asset_classes))
    state.labels_ran_at, state.labels_retry_at = now, None
    for message in label_alerts(run, state.label_watch):
        services.notify("critical", message)
    return True

def _audit_reminders(state: BotState, services: Services, now: datetime) -> bool:
    """Remind about open audit failures while the market is open (audit_reminders decides when one is due)"""
    if not is_market_open(state.calendar, now):
        return False
    with_connection(services, lambda conn: services.reminders(conn, now, state.calendar, state.audit_watch,
                                                              alert=_critical(services), notify=services.notify))
    return True

def _resend(state: BotState, services: Services, now: datetime) -> bool:
    """Resend the Discord messages that couldn't be sent earlier (notifications.retry_failed)"""
    services.retry()
    return True

STRATEGIES = Job("strategies", _load_strategies, "Couldn't load the strategies",
                 "Exits still run; no strategy runs until they load (tried again each tick).",
                 "Strategies loaded: they run again.")
CALENDAR = Job("calendar", _calendar, "Couldn't fetch the trading calendar",
               "With no calendar at all no cycle runs (exits included); tried again each tick.",
               "The trading calendar is back: cycles run on it.")
TRADABLE = Job("tradable", _tradable, "Couldn't sync the tradable tickers with Alpaca",
               "Yesterday's list stays; tried again each tick.", "Tradable tickers are synced again.")
WATCHLIST = Job("watchlist", _watchlist, "Couldn't build the watchlist",
                "Strategies see only the tickers they hold until it works (tried again each tick).",
                "The watchlist is built: strategies see their full list again.")
OPEN_STATUS = Job("open_status", _open_status, "Couldn't send the market-open message", "Tried again each tick.",
                  "The market-open message went out.")
CYCLE = Job("cycle", _cycle, "The trading cycle failed", "Tried again on the next tick.",
            "The trading cycle runs again.")
CLOSE_STATUS = Job("close_status", _close_status, "Couldn't send the market-closed message",
                   "Tried again each tick.", "The market-closed message went out.")
AUDIT = Job("audit", _audit, "The end-of-day audit job failed",
            "Stuck orders are settled and missed fills caught up before every audit; all three are tried again next "
            "tick.", "The end-of-day audit job runs again.")
LABELS = Job("labels", _labels, "The shadow labeler failed",
             f"Shadow buys wait for their labels; tried again in {AUDIT_RETRY_MINUTES} minutes.",
             "The shadow labeler runs again.")
AUDIT_REMINDERS = Job("audit_reminders", _audit_reminders, "Couldn't check the audit reminders", "Tried again each tick.",
                      "Audit reminders are checked again.")
RESEND = Job("resend", _resend, "Couldn't resend the failed Discord messages", "Tried again each tick.",
             "Failed Discord messages are resent again.")
FAILED_REPORT = Job("failed_report", _failed_report, "Couldn't report the failed Discord messages",
                    "Tried again each tick.", "The failed-message report went out.")

def run_job(state: BotState, services: Services, job: Job, now: datetime) -> bool:
    """Run one job; a failure is logged with its traceback, alerted and saved in bot_events once until it works

    Parameters:
        state (BotState): What the bot remembers; updated in place
        services (Services): Clients and functions
        job (Job): The job
        now (datetime): The tick's time, timezone-aware

    Returns:
        True when the job did its work
    """
    alert = lambda message: services.notify("critical", message)
    try:
        ran = job.run(state, services, now)
    except Exception as error:
        message = f"{job.broken}: {type(error).__name__}: {error}. {job.next_step}"
        if state.watch.failed(job.key, message, alert):
            health_log.error(f"Job {job.key} failed", exc_info=error)
            record_event(services, JOB_FAILED, f"{job.key}: {message}")
        return False
    if ran and state.watch.recovered(job.key, job.back, alert):
        record_event(services, JOB_RECOVERED, f"{job.key}: {job.back}")
    return ran

def tick(state: BotState, services: Services, now: datetime):
    """Run one tick: strategies, calendar and tradable sync first; with a calendar, the cycle (before the watchlist,
    so a slow screener never delays exits), watchlist, open status, close status, the end-of-day audit, the shadow
    labeler and the audit reminders; then the failed-message report, and a resend of failed messages when the cycle
    didn't run (it resends its own)

    Parameters:
        state (BotState): What the bot remembers; updated in place
        services (Services): Clients and functions
        now (datetime): The tick's time, timezone-aware
    """
    for job in (STRATEGIES, CALENDAR, TRADABLE):
        run_job(state, services, job, now)
    cycled = False
    if state.calendar is not None:
        if is_market_open(state.calendar, now):
            state.open_day = ny_date(now)
        cycled = run_job(state, services, CYCLE, now)
        for job in (WATCHLIST, OPEN_STATUS, CLOSE_STATUS, AUDIT, LABELS, AUDIT_REMINDERS):
            run_job(state, services, job, now)
    run_job(state, services, FAILED_REPORT, now)
    if not cycled:
        run_job(state, services, RESEND, now)
    routine_log.debug(f"Tick at {now:%H:%M:%S} UTC done")
