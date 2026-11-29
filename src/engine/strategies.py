"""
strategies.py
Run every due strategy on its tickers' closed candles and collect what they signal
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import datetime

#Third Party Libraries
from alpaca.common.exceptions import APIError
import pandas as pd
import pyodbc
import requests

#Local Imports
from config.constants import DATA_HEALTH_SAVE, DATA_HEALTH_THRESHOLDS, MARKET_DATA_PLAN
from data import check_candles, data_now, get_candles, should_save
from engine.candidates import Candidate
from engine.errors import ErrorWatch
from engine.keys import TimeFrameKey
from errors import UNREADABLE_ERRORS
from logger import ChangeLog, db_log, signals_log
from storage.connections import is_connection_error, rollback_quietly
from storage.health import insert_data_health

FETCH_ERRORS = (APIError, requests.exceptions.RequestException, *UNREADABLE_ERRORS)
"""What a candle fetch can raise: Alpaca refusing or unreachable, or an answer (or calendar) it can't use"""

@dataclass
class StrategyRun:
    """What one cycle's strategy run produced, for the rest of the cycle and its report; alerts holds every alert
    it sent (each is sent through send as it's raised, so a step that ends early can't lose one)"""
    candidates: list = field(default_factory=list)
    fetched: set = field(default_factory=set)
    alerts: list = field(default_factory=list)
    tickers_checked: int = 0
    tickers_bad: int = 0
    errors: int = 0
    send: object = None

    def alert(self, message: str):
        """Send an alert now and keep it in alerts"""
        self.alerts.append(message)
        if self.send is not None:
            self.send(message)

def _tickers(strategy_id: int, watchlist: list, positions: dict) -> set:
    """Return a strategy's tickers: the watchlist plus every ticker it holds, so it can always sell (D2)"""
    return set(watchlist) | {ticker for (owner, ticker), shares in positions.items() if owner == strategy_id}

def _alert_broken_checks(watch: ChangeLog, time_frame: str, broken: dict, result: StrategyRun):
    """Alert once for the tickers whose data check started failing this cycle (one message naming them), and once
    when none fails any more; a ticker that works again while others still fail is closed silently"""
    def check_key(ticker):
        return TimeFrameKey("data_check", time_frame, ticker)

    failing = {key.ticker for key in watch.failing
               if isinstance(key, TimeFrameKey) and key.kind == "data_check" and key.time_frame == time_frame}
    new = {ticker: problem for ticker, problem in broken.items() if ticker not in failing}
    for ticker, problem in sorted(new.items()):
        watch.failed(check_key(ticker), f"{time_frame} data check of {ticker} failed: {problem}")
    if new:
        listed = ", ".join(f"{ticker} ({problem})" for ticker, problem in sorted(new.items()))
        count = f"{len(new)} ticker{'' if len(new) == 1 else 's'}"
        result.alert(f"{time_frame} data checks failed on {count}: {listed}. Those tickers are skipped; the "
                             "others still run.")
    for ticker in failing - set(broken):
        if broken:
            watch.forget(check_key(ticker))
        else:
            watch.recovered(check_key(ticker), f"{time_frame} data check of {ticker} works again")
    if failing and not broken:
        result.alert(f"{time_frame} data checks work again.")

def _check_data(conn, candles: dict, time_frame: str, now: datetime, calendar: dict, profile: dict,
                result: StrategyRun, watch: ChangeLog, market_data_plan: str) -> set:
    """Grade each ticker's candles, save the rows DATA_HEALTH_SAVE asks for in one commit, count them in result,
    and return the tickers with no candles (or whose check raised: they're counted bad and as an error)

    A ticker whose check starts raising is alerted once (until every check works again), and a failed save once
    per time frame until it works again. A failed save (a data error or a bug) drops the rows (data_health is
    monitoring, not a DB-20 write) and counts one error; a lost connection is raised so the cycle ends.
    """
    stamp = pd.Timestamp(now)
    as_of = data_now(stamp, profile)
    rows, empty, broken = [], set(), {}
    for ticker, frame in candles.items():
        result.tickers_checked += 1
        try:
            row = check_candles(frame, time_frame, stamp, as_of, market_data_plan, DATA_HEALTH_THRESHOLDS, calendar)
        except Exception as error:
            result.tickers_bad += 1
            result.errors += 1
            empty.add(ticker)
            broken[ticker] = f"{type(error).__name__}: {error}"
            signals_log.exception(f"Data check of {ticker} ({time_frame}) failed; it's skipped this cycle: {error}")
            continue
        result.tickers_bad += row["status"] == "bad"
        if frame.empty:
            empty.add(ticker)
        if should_save(row["status"], DATA_HEALTH_SAVE):
            rows.append((ticker, row))
    _alert_broken_checks(watch, time_frame, broken, result)
    if not rows:
        return empty

    saved, problem = False, None
    try:
        for ticker, row in rows:
            insert_data_health(conn, ticker, row)
        conn.commit()
        saved = True
    except pyodbc.Error as error:
        if is_connection_error(error):
            raise
        problem = error
    except Exception as error:
        problem = error
    finally:
        if not saved:
            rollback_quietly(conn, "a data_health save")
    key = TimeFrameKey("data_health", time_frame)
    if problem is None:
        watch.recovered(key, f"{time_frame} data_health rows are saved again.", result.alert)
        return empty
    result.errors += 1
    db_log.error(f"Couldn't save {len(rows)} data_health rows for {time_frame}; they're dropped: {problem}",
                 exc_info=problem)
    watch.failed(key, f"Couldn't save {time_frame} data_health rows: {type(problem).__name__}: {problem}. They're "
                 "dropped; the strategies still run.", result.alert)
    return empty


def run_strategies(conn, data_client, due: list, *, watchlist: list, positions: dict, now: datetime,
                   calendar: dict, profile: dict, error_watch: ErrorWatch, fetch_watch: ChangeLog,
                   alert=None, market_data_plan: str = MARKET_DATA_PLAN) -> StrategyRun:
    """Run each due strategy on its tickers and return its signals as Candidates

    Parameters:
        conn (Connection): An open database connection; data_health rows are committed here
        data_client (StockHistoricalDataClient): Alpaca data client from alpaca_client.py
        due (list): (Strategy, strategy_id) for each strategy due this tick
        watchlist (list): Today's watchlist tickers
        positions (dict): {(strategy_id, ticker): shares held}
        now (datetime): The cycle's time, timezone-aware
        calendar (dict): Trading days from market_calendar.get_calendar
        profile (dict): The market data profile
        error_watch (ErrorWatch): Which strategy is failing on which ticker
        fetch_watch (ChangeLog): Which time frames' candle fetch is failing
        alert (callable | None): Sends an alert as soon as it's raised; None only keeps it in the run's alerts
        market_data_plan (str): The plan's name, saved on each data_health row

    Returns:
        The StrategyRun
    """
    result = StrategyRun(send=alert)
    by_time_frame = {}
    for strategy, strategy_id in due:
        by_time_frame.setdefault(strategy.TIME_FRAME, []).append((strategy, strategy_id))

    for time_frame, group in sorted(by_time_frame.items()):
        names = ", ".join(sorted(strategy.NAME for strategy, _ in group))
        key = TimeFrameKey("run", time_frame)
        try:
            ran = _run_time_frame(conn, data_client, time_frame, group, names, watchlist=watchlist,
                                  positions=positions, now=now, calendar=calendar, profile=profile,
                                  error_watch=error_watch, fetch_watch=fetch_watch, result=result,
                                  market_data_plan=market_data_plan)
        except pyodbc.Error as error:
            if is_connection_error(error):
                raise
            problem = error
        except Exception as error:
            problem = error
        else:
            if ran:
                fetch_watch.recovered(key, f"The {time_frame} strategies run again.", result.alert)
            continue
        rollback_quietly(conn, f"the {time_frame} strategies")
        result.errors += 1
        message = (f"Couldn't run the {time_frame} strategies ({names}): {type(problem).__name__}: {problem}. "
                   "The other time frames still run.")
        if fetch_watch.failed(key, message, result.alert):
            signals_log.error(f"The {time_frame} strategies failed", exc_info=problem)
    return result

def _run_time_frame(conn, data_client, time_frame: str, group: list, names: str, *, watchlist: list,
                    positions: dict, now: datetime, calendar: dict, profile: dict, error_watch: ErrorWatch,
                    fetch_watch: ChangeLog, result: StrategyRun, market_data_plan: str) -> bool:
    """Fetch one time frame's candles, check them, and run its due strategies on them; adds to result and returns
    whether the strategies ran (False when the fetch failed)"""
    tickers_of = {strategy_id: _tickers(strategy_id, watchlist, positions) for _, strategy_id in group}
    tickers = sorted(set().union(*tickers_of.values()))
    lookback = max(strategy.LOOKBACK_WINDOW for strategy, _ in group)
    try:
        candles = get_candles(data_client, tickers, time_frame, lookback, profile, now, calendar)
    except FETCH_ERRORS as error:
        result.errors += 1
        message = (f"Couldn't fetch {time_frame} candles for {names}: {type(error).__name__}: {error}. Those "
                   "strategies skip until it works; exits still run.")
        if fetch_watch.failed(TimeFrameKey("fetch", time_frame), message, result.alert):
            signals_log.warning(f"Couldn't fetch {time_frame} candles", exc_info=error)
        return False
    fetch_watch.recovered(TimeFrameKey("fetch", time_frame),
                          f"{time_frame} candles are back; {names} {'runs' if len(group) == 1 else 'run'} again.",
                          result.alert)
    empty = _check_data(conn, candles, time_frame, now, calendar, profile, result, fetch_watch, market_data_plan)
    for strategy, strategy_id in group:
        result.fetched.add(strategy.NAME)
        failed, clean = {}, set()
        for ticker in sorted(tickers_of[strategy_id] - empty):
            held = positions.get((strategy_id, ticker), 0)
            try:
                own = candles[ticker].tail(strategy.LOOKBACK_WINDOW).reset_index(drop=True).copy()
                signal = strategy.generate_signal(ticker, own, held)
            except Exception as error:
                failed[ticker] = f"{type(error).__name__}: {error}"
                signals_log.exception(f"{strategy.NAME} failed on {ticker}; its other tickers still run")
                continue
            clean.add(ticker)
            if signal is None or (signal.side == "sell" and held == 0):
                continue
            result.candidates.append(Candidate(strategy.NAME, strategy_id, signal))
        result.errors += len(failed)
        for message in error_watch.update(strategy.NAME, tickers_of[strategy_id], failed, clean):
            result.alert(message)
    return True
