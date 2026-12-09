"""
jobs.py
One tick of the bot (APP-3): load the strategies, keep the calendar and tradable tickers fresh, build the watchlist at
the open, run the trading cycle while the market is open, send the status messages, run the end-of-day audit and the
shadow labeler after startup and after the close, remind about open audit failures and send the hourly digests and
daily summaries; each job retried until it works, alerted once when it breaks and once when it's back
"""

#Standard Library
from dataclasses import dataclass
from datetime import datetime, timedelta

#Local Imports
from app.clock import NEW_YORK, calendar_range, daily_due, ny_date
from app.settings_check import unknown_priority_names
from app.state import BotState, Services
from audit import BATCH_STOPPING_CAUSES, CALENDAR_TRADING_DAYS, audit_time
from config.constants import (AUDIT_QUIET_MINUTES_BEFORE_CLOSE, AUDIT_RETRY_MINUTES, CALENDAR_DAYS_AHEAD,
                              ENABLED_HOLDING_TYPES, END_OF_DAY_CLOSE_MINUTES, LAST_BUY_MINUTES_BEFORE_CLOSE,
                              MAX_OPEN_POSITIONS, MAX_TICKERS, MIN_TRADES_FOR_POPULAR, SCREEN_FAILED_SHARE_ALERT,
                              SCREENER_SOURCE, YFINANCE_INFO_SECONDS, YFINANCE_TIMEOUT_SECONDS)
from data import estimate_data_calls, fit_tickers, is_market_open, session_times
from engine import ANSWER_WRITE, CycleInputs
from execution import BrokerUnavailable
from labels import label_alerts
from ml import feature_candles
from logger import db_log, health_log, routine_log
from monitoring import (DIGEST_KINDS, SUMMARY_KINDS, asset_of, beat, digest_window, digests_sent, record_modes, rollup,
                        saved_modes, send_digests, send_summaries, summaries_sent, summary_due)
from storage.connections import to_db_time
from storage.events import insert_bot_event
from strategies import load_strategies, skip_alert
from watchlist import Watchlist, build_watchlist, due_run, restore_watchlist, sync_tradable

JOB_FAILED = "job_failed"
JOB_RECOVERED = "job_recovered"
DATABASE_FULL = "database_full"
DATA_BUDGET_CAPPED = "data_budget_capped"

class OrdersStillStuck(Exception):
    """Settling left bot orders stuck, so the audit waits: their fills would be recorded as manual"""

@dataclass(frozen=True)
class Job:
    """One step of a tick: run(state, services, now) returns True when it did its work (False when not due), and
    raises when it couldn't; its failure and recovery go to channel (health for a job whose failure blocks no sell
    and loses no trade record, 6.5b D3)"""
    key: str
    run: object
    broken: str
    next_step: str
    back: str
    channel: str = "critical"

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

def record_event(services, event_type: str, details: str | None, *, process: str | None = None) -> bool:
    """Save one bot_events row on its own connection; a failure (the database may be the problem) is only logged,
    with its traceback

    Parameters:
        services (Services | Reporter): Where the connection comes from
        event_type (str): What happened, e.g. "job_failed"
        details (str | None): A readable description
        process (str | None): The process the row is about, None for none

    Returns:
        True if the row was saved
    """
    def save(conn):
        insert_bot_event(conn, event_type, details, process=process)
        conn.commit()

    try:
        with_connection(services, save)
    except Exception as error:
        db_log.warning(f"Couldn't save bot_events {event_type} ({details}): {type(error).__name__}: {error}",
                       exc_info=error)
        return False
    return True

def _today_watchlist(state: BotState, now: datetime) -> Watchlist:
    """Return today's watchlist, or an empty one when it isn't built yet today (never an earlier day's)"""
    return state.watchlist if state.watchlist_day == ny_date(now) else Watchlist()

def _load_strategies(state: BotState, services: Services, now: datetime) -> bool:
    """Load the strategies once (CFG-6 startup): register new ones, skip and alert the ones that can't run (critical
    when one holds open positions or has a buy still working, since its sells won't run; health otherwise, 6.5b D3,
    6.5c D3)"""
    if state.runnable is not None:
        return False

    def load(conn):
        result = load_strategies(conn, services.strategies, state.settings.profile)
        conn.commit()
        return result

    runnable, skipped = with_connection(services, load)
    message = skip_alert(skipped)
    if message:
        holds = any(skip["open_positions"] or skip["working_buys"] for skip in skipped)
        services.notify("critical" if holds else "health", message)
    unknown = unknown_priority_names(state.settings.strategy_priority, runnable)
    if unknown:
        health_log.info(f"STRATEGY_PRIORITY names no runnable strategy: {unknown}; they're ignored when ordering buys")
    state.runnable = runnable
    return True

def _data_budget(state: BotState, services: Services, now: datetime) -> bool:
    """Work out the watchlist's cap once the strategies load (APP-12); a failure leaves the list at MAX_TICKERS and
    is tried again each tick, while the strategies run"""
    if state.runnable is None or state.max_tickers is not None:
        return False
    state.max_tickers = _fit_data_budget(state, services, state.runnable)
    return True

def _candles_read(runnable: dict) -> dict:
    """Return {time frame: candles each ticker reads} for the runnable strategies: the most any strategy on that time
    frame needs, its own lookback or its features'"""
    reads = {}
    for strategy in runnable.values():
        rows = max(strategy.LOOKBACK_WINDOW, feature_candles(strategy.ASSET_CLASS))
        reads[strategy.TIME_FRAME] = max(reads.get(strategy.TIME_FRAME, 0), rows)
    return reads

def _fit_data_budget(state: BotState, services: Services, runnable: dict) -> int:
    """Return the most watchlist tickers whose busiest minute fits the plan's data calls, with room for
    MAX_OPEN_POSITIONS held tickers off the list (APP-12, 6.6 D4); a cap below MAX_TICKERS is saved in bot_events and
    alerted critical at every start while it holds, never a stop"""
    settings = state.settings
    reads = _candles_read(runnable)
    calls = estimate_data_calls(reads, MAX_TICKERS + MAX_OPEN_POSITIONS, settings.cycle_seconds)
    fits = fit_tickers(reads, MAX_TICKERS, settings.cycle_seconds, settings.data_max_calls, held=MAX_OPEN_POSITIONS)
    routine_log.info(f"Data API budget: the busiest minute makes {calls} of {settings.data_max_calls} calls at "
                     f"{MAX_TICKERS} tickers and {MAX_OPEN_POSITIONS} held ({settings.market_data_plan} plan)")
    if fits < MAX_TICKERS:
        message = (f"Data API budget: {MAX_TICKERS} tickers and {MAX_OPEN_POSITIONS} held would make {calls} data "
                   f"calls in the busiest minute, over the {settings.market_data_plan} plan's "
                   f"{settings.data_max_calls}. The watchlist is capped at "
                   f"{fits} tickers until the settings change (MAX_TICKERS, CYCLE_SECONDS, the strategies' time "
                   "frames or MARKET_DATA_PLAN).")
        record_event(services, DATA_BUDGET_CAPPED, message)
        services.notify("critical", message)
    return fits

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
    state.tradable, state.done["tradable"] = tradable, ny_date(now)
    return True

def _tradable_or_none(state: BotState, services: Services, today):
    """Return Alpaca's tradable list for the watchlist: today's synced one, else a fresh one, or None (filter skipped)
    when Alpaca doesn't answer"""
    if state.done.get("tradable") == today and state.tradable is not None:
        return state.tradable
    try:
        return services.broker.get_tradable_tickers()
    except BrokerUnavailable as error:
        health_log.warning(f"Watchlist built without Alpaca's tradable list: {error}")
        return None

def _last_screen_time(state: BotState, now: datetime) -> datetime:
    """Return when screening stops today: the latest of the enabled holding types' last buy times (a later screen
    can't lead to a buy; a type with none screens until the close), but early enough that a whole screen (its time
    limit and one lookup running past it) ends before the earliest end-of-day close, so it never delays the sweep"""
    _, close = session_times(state.calendar, now)
    buy_minutes = min((LAST_BUY_MINUTES_BEFORE_CLOSE.get(holding_type, 0) for holding_type in ENABLED_HOLDING_TYPES),
                      default=0)
    sweep_minutes = max((END_OF_DAY_CLOSE_MINUTES.get(holding_type, 0) for holding_type in ENABLED_HOLDING_TYPES),
                        default=0)
    longest_screen = timedelta(seconds=state.settings.screener_max_seconds
                               + max(YFINANCE_TIMEOUT_SECONDS, YFINANCE_INFO_SECONDS))
    return min(close - timedelta(minutes=buy_minutes), close - timedelta(minutes=sweep_minutes) - longest_screen)

def _restore_today(state: BotState, services: Services, today, max_tickers: int):
    """Start the day's list from what today's runs saved (the popular fill alone when none ran)"""
    restored = with_connection(services, lambda conn: restore_watchlist(conn, today, MIN_TRADES_FOR_POPULAR,
                                                                        max_tickers))
    state.watchlist, state.watchlist_day = restored.watchlist, today
    state.screen_runs, state.screen_retry_at, state.watchlist_sent = restored.runs, None, None

def _screen_and_save(state: BotState, services: Services, today, run: int, max_tickers: int) -> str:
    """Screen for one run, save its hits with the list they leave, and return what it skipped, for the message"""
    screened = services.screen()
    tradable = _tradable_or_none(state, services, today)
    skipped = ", ".join([f"{cause} {count}" for cause, count in sorted(screened.skipped.items())]
                        + (["tradable filter"] if tradable is None else []))

    def build(conn):
        built = build_watchlist(conn, list(screened.hits), today, SCREENER_SOURCE, MIN_TRADES_FOR_POPULAR,
                                max_tickers, tradable, run_minute=run,
                                screener_version=state.settings.screener_version, earlier=state.watchlist,
                                skipped=skipped)
        conn.commit()
        return built

    state.watchlist = with_connection(services, build)
    state.screen_runs = state.screen_runs | {run}
    _watch_screen_quality(state, services, run, screened)
    return skipped

def _watch_screen_quality(state: BotState, services: Services, run: int, screened):
    """Alert health once when a saved run had more than SCREEN_FAILED_SHARE_ALERT of its checked candidates fail or
    left some at its time limit (it still counts as done), and once when a run is clean again; a run with nothing
    to check tells neither"""
    if not screened.checked and not screened.late:
        return
    clean = screened.failed <= screened.checked * SCREEN_FAILED_SHARE_ALERT and not screened.late
    state.watch.update("screen_quality", clean,
                       f"Screener run {run}: {screened.failed} of {screened.checked} candidates checked failed and "
                       f"{screened.late} ran out of time; the run counts as done, so its list may miss hits",
                       "Screener runs are clean again: the last run checked its candidates",
                       lambda message: services.notify("health", message))

def _announce(state: BotState, services: Services, heading: str):
    """Send the list to routine when it isn't the one last announced today"""
    tickers = state.watchlist.tickers
    if tickers == state.watchlist_sent:
        return
    services.notify("routine", f"{heading}: {len(tickers)} tickers: {', '.join(tickers) or 'none'}")
    state.watchlist_sent = tickers

def _trim(state: BotState, max_tickers: int) -> bool:
    """Cut today's list to the data API budget's cap when it's longer (the strategies loaded after it was built)"""
    if len(state.watchlist.tickers) <= max_tickers:
        return False
    state.watchlist = Watchlist.of(list(state.watchlist.tickers[:max_tickers]), state.watchlist.hits())
    return True

def _watchlist(state: BotState, services: Services, now: datetime) -> bool:
    """Keep today's watchlist while the market is open (6.6 D1-D3): restored from what today's runs saved, then
    screened at each SCREEN_RUN_MINUTES (missed runs as one screen); a failed screen leaves the popular fill, is
    raised to be alerted, and waits SCREEN_RETRY_MINUTES; nothing is screened from _last_screen_time; a list longer
    than the data API budget's cap is cut to it; only a tick with no retry waiting and no screen failed since the
    last one that worked counts as working (alert on change)"""
    today = ny_date(now)
    if not is_market_open(state.calendar, now):
        return False
    settings = state.settings
    max_tickers = MAX_TICKERS if state.max_tickers is None else state.max_tickers
    did = False
    heading = f"Watchlist for {today}"
    if state.watchlist_day != today:
        _restore_today(state, services, today, max_tickers)
        did = True
        if state.screen_runs:
            heading = f"Watchlist restored after a restart ({today})"
    if _trim(state, max_tickers):
        did = True
        heading = f"Watchlist for {today} cut to {max_tickers} tickers by the data API budget"
    opened, _ = session_times(state.calendar, now)
    run = due_run(settings.screen_run_minutes, state.screen_runs, opened, now,
                  stop_at=_last_screen_time(state, now), retry_at=state.screen_retry_at)
    if run is not None:
        first = not state.screen_runs
        try:
            skipped = _screen_and_save(state, services, today, run, max_tickers)
        except Exception:
            state.screen_retry_at, state.screen_failed = now + timedelta(minutes=settings.screen_retry_minutes), True
            try:
                _announce(state, services, heading if state.screen_runs
                          else f"Watchlist for {today}, popular fill only until the screener works")
            except Exception as error:
                health_log.error(f"Couldn't announce the watchlist: {type(error).__name__}: {error}")
            raise
        state.screen_retry_at, state.screen_failed = None, False
        did = True
        heading = f"Watchlist for {today}" if first else f"Watchlist for {today} updated by the {run}-minute screen"
        if skipped:
            heading += f" (skipped {skipped})"
    _announce(state, services, heading)
    return did and state.screen_retry_at is None and not state.screen_failed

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

WHAT_CLEARS = {ANSWER_WRITE: " Alpaca may hold an order the database doesn't show in full; buys stay blocked until "
                             "an order saves in full. Check Alpaca before restarting: a restart clears this but "
                             "forgets a close in progress."}

def _alert_failed_writes(state: BotState, services: Services):
    """Alert each save that started failing since the last cycle, and each that works again (DB-20, 6.5 D4)"""
    alert = lambda message: services.notify("critical", message)
    failing = set(state.cycle_state.failed_writes)
    for name in sorted(failing):
        state.write_watch.failed(name, f"Buys blocked: `{name}` saves are failing; exits still run."
                                       f"{WHAT_CLEARS.get(name, '')}", alert)
    for name in sorted(state.write_watch.failing - failing):
        state.write_watch.recovered(name, f"`{name}` saves work again; they no longer block buys.", alert)

def _cycle(state: BotState, services: Services, now: datetime) -> bool:
    """Run one trading cycle while the market is open, with the startup-checked settings; then alert the saves that
    started or stopped failing, even when the cycle raised"""
    if not is_market_open(state.calendar, now):
        return False
    settings = state.settings
    inputs = CycleInputs(trading_client=services.trading_client, data_client=services.data_client,
                         broker=services.broker, calendar=state.calendar, watchlist=_today_watchlist(state, now),
                         runnable=dict(state.runnable or {}), now=now, git_commit=services.git_commit,
                         profile=settings.profile, trading_mode=services.trading_mode, notify=services.notify,
                         connect=services.connect, retry=services.retry, buy_order=settings.buy_order,
                         strategy_priority=settings.strategy_priority, market_data_plan=settings.market_data_plan,
                         entry_model=settings.entry_model, orders_probe_seconds=settings.orders_probe_seconds)
    try:
        state.cycle_report = services.cycle(inputs, state.cycle_state)
    finally:
        _alert_failed_writes(state, services)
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
    asset_classes = _asset_classes(state)
    run = with_connection(services, lambda conn: services.label(conn, services.data_client, state.calendar, now,
                                                                profile=state.settings.profile,
                                                                asset_classes=asset_classes))
    state.labels_ran_at, state.labels_retry_at = now, None
    for message in label_alerts(run, state.label_watch):
        services.notify("health", message)
    return True

def _asset_classes(state: BotState) -> dict:
    """Return {strategy name: ASSET_CLASS} of the loaded strategies"""
    return {name: strategy.ASSET_CLASS for name, strategy in state.runnable.items()}

def _digests(state: BotState, services: Services, now: datetime) -> bool:
    """Send the trades and shadowing digests of each window that's due, once the strategies load (their asset classes
    route the messages); a failed run forgets what it remembered, so the next one reads bot_events again and never
    sends a saved digest twice (6.5b D2, D4); it connects only to read bot_events after a start and when a window is
    due, and its queries wait at most HEALTH_QUERY_SECONDS"""
    if state.runnable is None:
        return False
    before, minutes = state.digests_sent, state.settings.digest_minutes
    if before is not None and all(digest_window(state.calendar, now, before.get(kind), minutes) is None
                                  for kind in DIGEST_KINDS):
        return False

    def send(conn):
        conn.timeout = state.settings.health_query_seconds
        sent = digests_sent(conn) if before is None else before
        return send_digests(conn, state.calendar, now, sent, minutes, _asset_classes(state), services.notify)

    try:
        state.digests_sent = with_connection(services, send)
    except Exception:
        state.digests_sent = None
        raise
    return state.digests_sent != before

def _finished_today(ran_at: datetime | None, state: BotState, now: datetime) -> bool:
    """Return True when a job last ran cleanly at or after today's audit time"""
    ready_at = audit_time(state.calendar, now)
    return ran_at is not None and ready_at is not None and ran_at >= ready_at

def _summaries(state: BotState, services: Services, now: datetime) -> bool:
    """Send the daily trades and shadow summaries after the close: each once its job (the audit, the labeler) ran
    today, or late at SUMMARY_LATEST_TIME; a failed run forgets what it remembered, so the next one reads bot_events
    again and never sends a saved summary twice (6.5b D2, D5); it connects only after the close when a summary may be
    due, and its queries wait at most HEALTH_QUERY_SECONDS"""
    _, close_at = session_times(state.calendar, now)
    if state.runnable is None or close_at is None or now < close_at:
        return False
    before, latest = state.summaries_sent, state.settings.summary_latest_time
    ready = {"summary_trades": _finished_today(state.audit_ran_at, state, now),
             "summary_shadow": _finished_today(state.labels_ran_at, state, now)}
    if before is not None and all(summary_due(state.calendar, now, before.get(kind), ready[kind], latest) is None
                                  for kind in SUMMARY_KINDS):
        return False
    classes = _asset_classes(state)
    strategy_assets = {asset_of(classes, name, strategy.DEFAULT_HOLDING_TYPE)
                       for name, strategy in state.runnable.items()}

    def send(conn):
        conn.timeout = state.settings.health_query_seconds
        sent = summaries_sent(conn) if before is None else before
        return send_summaries(conn, state.calendar, now, sent, ready, latest, classes, strategy_assets,
                              services.notify)

    try:
        state.summaries_sent = with_connection(services, send)
    except Exception:
        state.summaries_sent = None
        raise
    return state.summaries_sent != before

def _modes(state: BotState, services: Services, now: datetime) -> bool:
    """Save and announce each strategy mode change since the last saved one (a strategy's first is saved quietly);
    a failed run forgets what it remembered, so the next one reads bot_events again (MON-13, 6.5b D6); its queries wait
    at most HEALTH_QUERY_SECONDS"""
    before = state.modes

    def record(conn):
        conn.timeout = state.settings.health_query_seconds
        known = saved_modes(conn) if before is None else before
        return record_modes(conn, known, services.notify)

    try:
        state.modes = with_connection(services, record)
    except Exception:
        state.modes = None
        raise
    return state.modes != before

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

def _alert_database_full(state: BotState, services: Services, reading):
    """Alert health once when the database reaches DB_FULL_ALERT_PCT of its limit and once when it's back under
    DB_FULL_CLEAR_PCT, so a size hovering at the alert level doesn't flip; an unreadable size or limit changes
    nothing (DB-20, 6.5 D4)"""
    used_mb, max_mb = reading.db_used_mb, reading.db_max_mb
    if used_mb is None or not max_mb:
        return
    settings = state.settings
    percent = used_mb / max_mb * 100
    level = settings.db_full_clear_pct if DATABASE_FULL in state.watch else settings.db_full_alert_pct
    alert = lambda message: services.notify("health", message)
    state.watch.update(DATABASE_FULL, percent < level,
                       f"Database {percent:.0f}% full ({used_mb} of {max_mb} MB); the alert is at "
                       f"{settings.db_full_alert_pct:g}%.",
                       f"Database back under {settings.db_full_clear_pct:g}% full ({used_mb} of {max_mb} MB).", alert)

def _heartbeat(state: BotState, services: Services, now: datetime) -> bool:
    """Save this tick's heartbeat: the health readings and the cycle that ran since the last saved one (kept until a
    heartbeat saves; 6.5 D2). Its queries wait at most HEALTH_QUERY_SECONDS"""
    def save(conn):
        conn.timeout = state.settings.health_query_seconds
        reading = beat(conn, state.health_reader, (services.trading_client, services.data_client),
                       state.cycle_report, now)
        conn.commit()
        return reading

    reading = with_connection(services, save)
    state.cycle_report = None
    _alert_database_full(state, services, reading)
    return True

def _rollup(state: BotState, services: Services, now: datetime) -> bool:
    """Archive the hours of heartbeats that ended over an hour ago and delete archived raw rows older than
    HEALTH_RAW_DAYS, once a day from HEALTH_ROLLUP_TIME, in one transaction (6.5 D3)"""
    settings = state.settings
    if not daily_due(now, settings.health_rollup_time, state.done.get("rollup")):
        return False

    def archive(conn):
        result = rollup(conn, now, settings.health_raw_days)
        conn.commit()
        return result

    rolled, deleted = with_connection(services, archive)
    health_log.info(f"Health archive: {rolled} hourly row(s) added, {deleted} raw row(s) deleted")
    state.done["rollup"] = ny_date(now)
    return True

STRATEGIES = Job("strategies", _load_strategies, "Couldn't load the strategies",
                 "Exits still run; no strategy runs until they load (tried again each tick).",
                 "Strategies loaded: they run again.")
CALENDAR = Job("calendar", _calendar, "Couldn't fetch the trading calendar",
               "With no calendar at all no cycle runs (exits included); tried again each tick.",
               "The trading calendar is back: cycles run on it.")
DATA_BUDGET = Job("data_budget", _data_budget, "Couldn't work out the data API budget",
                  "Strategies run; the watchlist isn't capped below MAX_TICKERS and the rate limiter still guards "
                  "(tried again each tick).", "The data API budget is worked out: the watchlist cap applies.",
                  channel="health")
TRADABLE = Job("tradable", _tradable, "Couldn't sync the tradable tickers with Alpaca",
               "Yesterday's list stays; tried again each tick.", "Tradable tickers are synced again.")
WATCHLIST = Job("watchlist", _watchlist, "Couldn't build the watchlist",
                "Strategies see the popular fill (once it could be read) and the tickers they hold; a failed screen "
                "is tried again after SCREEN_RETRY_MINUTES, until the last buy time.",
                "The watchlist is built: strategies see their full list again.", channel="health")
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
             "The shadow labeler runs again.", channel="health")
DIGESTS = Job("digests", _digests, "Couldn't send the hourly digests",
              "Tried again each tick; a digest already saved isn't sent twice.", "The hourly digests go out again.",
              channel="health")
SUMMARIES = Job("summaries", _summaries, "Couldn't send the daily summaries",
                "Tried again each tick; a summary already saved isn't sent twice.", "The daily summaries go out again.",
                channel="health")
MODES = Job("modes", _modes, "Couldn't check the strategy modes", "Tried again each tick.",
            "Strategy mode changes are recorded again.", channel="health")
AUDIT_REMINDERS = Job("audit_reminders", _audit_reminders, "Couldn't check the audit reminders", "Tried again each tick.",
                      "Audit reminders are checked again.")
RESEND = Job("resend", _resend, "Couldn't resend the failed Discord messages", "Tried again each tick.",
             "Failed Discord messages are resent again.")
FAILED_REPORT = Job("failed_report", _failed_report, "Couldn't report the failed Discord messages",
                    "Tried again each tick.", "The failed-message report went out.")
ROLLUP = Job("rollup", _rollup, "Couldn't archive the heartbeats", "Tried again each tick.",
             "The heartbeats were archived.")
HEARTBEAT = Job("heartbeat", _heartbeat, "Couldn't save the heartbeat", "Tried again each tick.",
                "Heartbeats are saved again.")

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
    alert = lambda message: services.notify(job.channel, message)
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
    """Run one tick: strategies, the data API budget, calendar and tradable sync first; with a calendar, the cycle
    (before the watchlist, so a slow screener never delays exits), watchlist, open status, close status, the
    end-of-day audit, the shadow labeler, the audit reminders, the hourly digests and the daily summaries; then the strategy mode changes, the
    failed-message report, a resend of failed messages when the cycle didn't run (it resends its own), the nightly
    heartbeat archive, and the heartbeat (every tick, after the cycle)

    Parameters:
        state (BotState): What the bot remembers; updated in place
        services (Services): Clients and functions
        now (datetime): The tick's time, timezone-aware
    """
    for job in (STRATEGIES, DATA_BUDGET, CALENDAR, TRADABLE):
        run_job(state, services, job, now)
    cycled = False
    if state.calendar is not None:
        if is_market_open(state.calendar, now):
            state.open_day = ny_date(now)
        cycled = run_job(state, services, CYCLE, now)
        for job in (WATCHLIST, OPEN_STATUS, CLOSE_STATUS, AUDIT, LABELS, AUDIT_REMINDERS, DIGESTS, SUMMARIES):
            run_job(state, services, job, now)
    run_job(state, services, MODES, now)
    run_job(state, services, FAILED_REPORT, now)
    if not cycled:
        run_job(state, services, RESEND, now)
    run_job(state, services, ROLLUP, now)
    run_job(state, services, HEARTBEAT, now)
    routine_log.debug(f"Tick at {now:%H:%M:%S} UTC done")
