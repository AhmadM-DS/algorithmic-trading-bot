"""
labeler.py
The shadow labeler: after the close, simulate each shadow buy on the candles after it and save its label once
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial

#Third Party Libraries
from alpaca.common.exceptions import APIError
import pandas as pd
import pyodbc

#Local Imports
from config.constants import END_OF_DAY_CLOSE_MINUTES, LABEL_COST_PER_SHARE, LABEL_RETRY_DAYS, LABEL_TIME_FRAME
from data import COLUMNS, data_now, get_candles_between, to_minutes
from errors import UNREADABLE_ERRORS
from labels.rules import buy_day, expired, simulate, skip_reason
from labels.walk import LABEL_VERSION
from logger import ChangeLog, signals_log
from storage.connections import is_connection_error, rollback_quietly
from storage.events import insert_bot_event
from storage.labels import GIVEN_UP, SKIPPED, ShadowBuy, get_unlabeled_shadow_buys, save_label, save_label_status

DAY_ERRORS = (APIError, *UNREADABLE_ERRORS)
"""What a day's candle request can raise that fails only that day; an Alpaca outage among them is raised again"""
LISTED = 10
"""How many buys one alert names"""
NO_CANDLES = pd.DataFrame(columns=COLUMNS)

@dataclass
class LabelRun:
    """What one run of the labeler did, by shadow buy, and the buys that failed: {cause: [(ShadowBuy, error)]}"""
    retry_days: int = LABEL_RETRY_DAYS
    labeled: int = 0
    waiting: int = 0
    given_up: int = 0
    skipped: int = 0
    errors: int = 0
    failures: dict = field(default_factory=dict)

def label_shadow_buys(conn, data_client, calendar: dict, now: datetime, *, profile: dict, asset_classes: dict,
                      time_frame: str = LABEL_TIME_FRAME, cost_per_share: float = LABEL_COST_PER_SHARE,
                      retry_days: int = LABEL_RETRY_DAYS, close_minutes: dict | None = None) -> LabelRun:
    """Label every shadow buy that has no label yet, committing each one on its own

    A buy that can never be simulated is marked skipped. Each trading day's tickers come in one candle request. A
    buy with no label yet waits for the next run, and is marked given up once it's older than retry_days. A buy
    that fails (its day's request refused or unreadable, its candles unreadable, its save refused) is rolled back
    and counted under its cause in LabelRun.failures (label_alerts turns them into alerts); the others go on.

    Parameters:
        conn (Connection): An open database connection; this function commits
        data_client (StockHistoricalDataClient): Alpaca data client from alpaca_client.py
        calendar (dict): Trading days from market_calendar.get_calendar
        now (datetime): The current time, timezone-aware
        profile (dict): The market data profile
        asset_classes (dict): {strategy name: its ASSET_CLASS} for the strategies the bot loaded
        time_frame (str): LABEL_TIME_FRAME, the candles walked
        cost_per_share (float): LABEL_COST_PER_SHARE
        retry_days (int): LABEL_RETRY_DAYS
        close_minutes (dict | None): END_OF_DAY_CLOSE_MINUTES (minutes before the close, by holding type)

    Returns:
        The LabelRun

    Raises:
        An Alpaca outage (unreachable, 429, 5xx) or a lost database connection, so the job retries the run
    """
    close_minutes = END_OF_DAY_CLOSE_MINUTES if close_minutes is None else close_minutes
    rules = {"calendar": calendar, "asset_classes": asset_classes, "close_minutes": close_minutes}
    run, days = LabelRun(retry_days=retry_days), {}
    for buy in get_unlabeled_shadow_buys(conn):
        reason = skip_reason(buy, **rules)
        if reason is None:
            days.setdefault(buy_day(buy), []).append(buy)
        else:
            _mark(conn, buy, SKIPPED, reason, run)
    as_of = data_now(now, profile)
    simulate_one = partial(simulate, as_of=as_of, time_frame=time_frame, cost_per_share=cost_per_share, **rules)
    for day, buys in sorted(days.items()):
        candles, day_error = _day_candles(data_client, day, buys, calendar, now, as_of, profile, time_frame)
        for buy in buys:
            _label(conn, buy, candles.get(buy.ticker, NO_CANDLES), day_error, now, run, simulate_one)
    signals_log.info(f"Shadow labeler: labeled {run.labeled}, waiting {run.waiting}, given up {run.given_up}, "
                     f"skipped {run.skipped}, errors {run.errors}")
    return run

def label_alerts(run: LabelRun, watch: ChangeLog) -> list:
    """Return the alerts for one run: each cause that started failing (naming its buys) and each that's gone; a
    cause still failing gives none

    Parameters:
        run (LabelRun): What label_shadow_buys returned
        watch (ChangeLog): The causes failing now, kept between runs (empty after a restart)

    Returns:
        A list of messages to send to health
    """
    messages = []
    for cause, failed in run.failures.items():
        buys = [f"{buy.signal_id} ({buy.strategy} {buy.ticker})" for buy, _ in failed]
        more = len(buys) - LISTED
        listed = ", ".join(buys[:LISTED]) + (f" and {more} more in signals.log" if more > 0 else "")
        error = failed[0][1]
        message = (f"Couldn't label {len(buys)} shadow buy(s), {cause}: {error}. Buys: {listed}. The other buys are "
                   f"still labeled; these are tried again next run and given up after {run.retry_days} days.")
        if watch.failed(cause, message):
            signals_log.error(f"Shadow labels failed ({cause}) for {', '.join(buys)}", exc_info=error)
            messages.append(message)
    for cause in sorted(set(watch.failing) - set(run.failures)):
        message = f"Shadow labels work again: no buy fails with {cause} now."
        if watch.recovered(cause, message):
            messages.append(message)
    return messages

def _day_candles(data_client, day, buys: list, calendar: dict, now: datetime, as_of: datetime, profile: dict,
                 time_frame: str) -> tuple:
    """Return (the day's candles per ticker, None), or ({}, the error) when only that day's request failed; an
    Alpaca outage is raised"""
    session = calendar.get(day)
    start = pd.Timestamp(min(buy.generated_at for buy in buys)).floor(f"{to_minutes(time_frame)}min")
    if session is None or start >= as_of:
        return {}, None
    tickers = sorted({buy.ticker for buy in buys})
    try:
        return get_candles_between(data_client, tickers, time_frame, start.to_pydatetime(),
                                   session["close"].to_pydatetime(), profile, now, calendar), None
    except DAY_ERRORS as error:
        if _is_outage(error):
            raise
        return {}, error

def _is_outage(error: Exception) -> bool:
    """Return True for an Alpaca answer that means it can't serve anyone now (no status, 429, 5xx)"""
    if not isinstance(error, APIError):
        return False
    status = error.status_code
    return status is None or status == 429 or status >= 500

def _label(conn, buy: ShadowBuy, candles: pd.DataFrame, error: Exception | None, now: datetime, run: LabelRun,
           simulate_one):
    """Save one buy's label (simulate_one(buy, candles), rules.simulate with the run's settings), or leave it
    waiting, or give it up once it's expired; a failure (the day's error, unreadable candles, a refused save) is
    counted under its cause"""
    simulated = None
    if error is None:
        try:
            simulated = simulate_one(buy, candles)
        except UNREADABLE_ERRORS as unreadable:
            error = unreadable
    try:
        if simulated is not None:
            if save_label(conn, buy.signal_id, simulated.pnl, simulated.exit_reason, LABEL_VERSION):
                conn.commit()
                run.labeled += 1
        elif expired(buy, now, run.retry_days):
            _mark(conn, buy, GIVEN_UP, f"No label within {run.retry_days} days (LABEL_RETRY_DAYS)", run)
        elif error is None:
            run.waiting += 1
    except pyodbc.Error as refused:
        if is_connection_error(refused):
            raise
        rollback_quietly(conn, f"the label of shadow buy {buy.signal_id}")
        error = refused
    if error is not None:
        run.errors += 1
        run.failures.setdefault(type(error).__name__, []).append((buy, error))

def _mark(conn, buy: ShadowBuy, status: str, reason: str, run: LabelRun):
    """Take a buy off the labeler's list for good (label_status), with a bot_events record of why, in one commit"""
    if not save_label_status(conn, buy.signal_id, status):
        return
    insert_bot_event(conn, f"shadow_label_{status}", f"Shadow buy {buy.signal_id} ({buy.strategy} {buy.ticker}): "
                     f"{reason}", buy.strategy_id)
    conn.commit()
    signals_log.info(f"Shadow buy {buy.signal_id} {status}: {reason}")
    if status == SKIPPED:
        run.skipped += 1
    else:
        run.given_up += 1
