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
import ml
from config.constants import DATA_HEALTH_SAVE, DATA_HEALTH_THRESHOLDS, MARKET_DATA_PLAN
from data import check_candles, data_now, get_candles, lookback_only, should_save
from engine.candidates import Candidate
from engine.errors import DataCheckWatch, ErrorWatch, with_held_note
from engine.keys import SnapshotKey, TimeFrameKey
from errors import UNREADABLE_ERRORS
from logger import ChangeLog, db_log, signals_log
from risk import RiskContext
from storage.connections import is_connection_error, rollback_quietly
from storage.health import insert_data_health
from strategies import Signal
from watchlist import Watchlist

FETCH_ERRORS = (APIError, requests.exceptions.RequestException, *UNREADABLE_ERRORS)
"""What a candle fetch can raise: Alpaca refusing or unreachable, or an answer (or calendar) it can't use"""


@dataclass
class StrategyRun:
    """What one cycle's strategy run produced, for the rest of the cycle and its report; alerts holds every alert
    it sent (each is sent through send as it's raised, so a step that ends early can't lose one); fetched is
    {strategy: its tickers} for each strategy that ran; market is {time frame: whether its fetch brought the market's
    candles}, for each time frame whose fetch worked; in_snapshot is {strategy: whether the risk snapshot has it}, for
    each strategy that ran with a snapshot (both alerted after the sells, by report_gaps)"""
    candidates: list = field(default_factory=list)
    fetched: dict = field(default_factory=dict)
    market: dict = field(default_factory=dict)
    in_snapshot: dict = field(default_factory=dict)
    alerts: list = field(default_factory=list)
    tickers_checked: int = 0
    tickers_bad: int = 0
    errors: int = 0
    send: object = None
    send_urgent: object = None

    def alert(self, message: str):
        """Send an alert now and keep it in alerts"""
        self.alerts.append(message)
        if self.send is not None:
            self.send(message)

    def urgent(self, message: str):
        """Send an alert that stops a held position's sell signal now (through send when there's no urgent sender)
        and keep it in alerts"""
        if self.send_urgent is None:
            self.alert(message)
            return
        self.alerts.append(message)
        self.send_urgent(message)

    def channel(self, blocks_sell: bool):
        """Return urgent for an alert that stops a held position's sell signal, else alert (6.5b D3)"""
        return self.urgent if blocks_sell else self.alert

def _tickers(strategy_id: int, watchlist: Watchlist, positions: dict, held_only: frozenset) -> set:
    """Return a strategy's tickers: every ticker it holds, so it can always sell (D2), plus the watchlist unless it
    runs only for its sells (an off strategy, 6.5c D2)"""
    held = {ticker for (owner, ticker), shares in positions.items() if owner == strategy_id}
    return held if strategy_id in held_only else set(watchlist.tickers) | held

def _held(group: list, positions: dict) -> set:
    """Return the tickers the group's strategies hold shares of"""
    owners = {strategy_id for _, strategy_id in group}
    return {ticker for (owner, ticker), shares in positions.items() if owner in owners and shares}

def _route(urgent: set, group, was_open: bool, messages: list, blocks_sell: bool, result: StrategyRun,
           escalation: str):
    """Send a watch's messages about one group of failures (a time frame's fetch, run or data checks, or one
    strategy's tickers) to critical while any of them stops a held position's sell signal, and until the group's
    recovery is sent; a group already failing on health when that starts is escalated to critical once (6.5b D3)"""
    if not was_open:
        urgent.discard(group)
    if blocks_sell and group not in urgent:
        urgent.add(group)
        if was_open:
            signals_log.warning(escalation)
            result.urgent(escalation)
    send = result.channel(group in urgent)
    for message in messages:
        send(message)

def _still_failing(message: str) -> str:
    """Return the escalation of a time frame's failure that's still open when a position is held"""
    return f"Still failing, and a position is now held, so its sell signals stop: {message}"

def _watch(watch: ChangeLog, key, ok: bool, message: str, blocks_sell: bool, result: StrategyRun) -> bool:
    """Record one check of a time frame's key in the fetch watch and route its alert; return True when this call
    logged"""
    was_open, messages = key in watch, []
    logged = watch.update(key, ok, message, message, messages.append)
    _route(watch.urgent, key, was_open, messages, blocks_sell and not ok, result, _still_failing(message))
    return logged

def _market_candles(candles: dict, wanted: list, time_frame: str, result: StrategyRun) -> pd.DataFrame | None:
    """Return the market's candles from this fetch, or None, and note in result whether they came; nothing is noted
    when the fetch didn't ask for them"""
    if ml.MARKET_TICKER not in wanted:
        return None
    market = candles.get(ml.MARKET_TICKER)
    came = market is not None and not market.empty
    result.market[time_frame] = came
    return market if came else None

def report_gaps(run: StrategyRun, fetch_watch: ChangeLog, snapshot_watch: ChangeLog, alert):
    """Alert once when a time frame's fetch brings no market candles, or a running strategy isn't in the risk
    snapshot, and once when that ends; called after the sells, so a slow alert never delays one. What this run didn't
    learn (a failed fetch, no snapshot) stays as it was.

    Parameters:
        run (StrategyRun): This cycle's strategy run
        fetch_watch (ChangeLog): The fetch watch
        snapshot_watch (ChangeLog): The snapshot watch
        alert (callable): Sends an alert
    """
    for strategy, found in sorted(run.in_snapshot.items()):
        snapshot_watch.update(SnapshotKey(strategy), found,
                              f"{strategy} isn't in the risk snapshot: its signals are saved without the bot features "
                              "until it is.",
                              f"{strategy} is in the risk snapshot again; its bot features are saved again.", alert)
    for time_frame, came in sorted(run.market.items()):
        fetch_watch.update(TimeFrameKey("market", time_frame), came,
                           f"No {ml.MARKET_TICKER} candles came with the {time_frame} fetch: {time_frame} signals are "
                           "saved without the market features until they're back.",
                           f"{ml.MARKET_TICKER} {time_frame} candles are back; the market features are saved again.",
                           alert)

def _bot_inputs(context: RiskContext | None, strategy_id: int, name: str, result: StrategyRun) -> ml.BotInputs | None:
    """Return one strategy's bot numbers from the risk snapshot, noting in result whether the snapshot has it (one
    error when it doesn't); None without a snapshot (the cycle alerts that) or when it isn't in it"""
    if context is None:
        return None
    try:
        state = context.strategy(strategy_id)
    except ValueError:
        result.in_snapshot[name] = False
        result.errors += 1
        return None
    result.in_snapshot[name] = True
    return ml.BotInputs(open_positions=context.position_count(), strategy_mode=state.mode,
                        strategy_open_positions=context.position_count(strategy_id),
                        strategy_daily_pnl=dict(state.daily_pnl), strategy_budget=state.effective_budget)

def _source(ticker: str, watchlist: Watchlist) -> str:
    """Return how the ticker got on the strategy's list, in ml's words: a screener hit, the popular fill, or only a
    position"""
    if ticker in watchlist.screened:
        return "screened"
    return "popular" if ticker in watchlist.tickers else "held"

def _check_data(conn, candles: dict, time_frame: str, now: datetime, calendar: dict, profile: dict,
                result: StrategyRun, watch: ChangeLog, check_watch: DataCheckWatch, market_data_plan: str,
                held: set) -> set:
    """Grade each ticker's candles, save the rows DATA_HEALTH_SAVE asks for in one commit, count them in result,
    and return the tickers with no candles (or whose check raised: they're counted bad and as an error)

    A ticker whose check starts raising is alerted once (until every check works again; urgent when a ticker in
    held is involved, since it gets no signal), and a failed save once per time frame until it works again. A
    failed save (a data error or a bug) drops the rows (data_health is monitoring, not a DB-20 write) and counts one
    error; a lost connection is raised so the cycle ends.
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
    was_open = any(key.time_frame == time_frame for key in check_watch.failing)
    messages = check_watch.update(time_frame, set(candles), broken, held)
    blocked = sorted(held & {key.ticker for key in check_watch.failing if key.time_frame == time_frame})
    _route(check_watch.urgent, time_frame, was_open, messages, bool(blocked), result,
           f"{time_frame} data checks still fail on {', '.join(blocked)}, which a {time_frame} strategy now holds: "
           "no sell signal for it until they work.")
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


def run_strategies(conn, data_client, due: list, *, watchlist: Watchlist, positions: dict,
                   context: RiskContext | None, now: datetime, calendar: dict, profile: dict, error_watch: ErrorWatch,
                   fetch_watch: ChangeLog, check_watch: DataCheckWatch, alert=None, urgent=None,
                   market_data_plan: str = MARKET_DATA_PLAN, held_only=frozenset()) -> StrategyRun:
    """Run each due strategy on its tickers and return its signals as Candidates, each with its features

    Parameters:
        conn (Connection): An open database connection; data_health rows are committed here
        data_client (StockHistoricalDataClient): Alpaca data client from alpaca_client.py
        due (list): (Strategy, strategy_id) for each strategy due this tick
        watchlist (Watchlist): Today's watchlist, with its screener hits
        positions (dict): {(strategy_id, ticker): shares held}
        context (RiskContext | None): This cycle's risk snapshot, for the bot features; None when it failed
        now (datetime): The cycle's time, timezone-aware
        calendar (dict): Trading days from market_calendar.get_calendar
        profile (dict): The market data profile
        error_watch (ErrorWatch): Which strategy is failing on which ticker
        fetch_watch (ChangeLog): Which time frames' candle fetch (or market candles) is failing
        check_watch (DataCheckWatch): Which tickers' data checks are failing
        alert (callable | None): Sends an alert as soon as it's raised; None only keeps it in the run's alerts
        urgent (callable | None): Sends an alert that stops a held position's sell signal (a failure on a held
            ticker, or of a time frame whose strategies hold one); None sends it through alert
        market_data_plan (str): The plan's name, saved on each data_health row
        held_only (frozenset): strategy_ids that run only on the tickers they hold (off strategies, for their sells)

    Returns:
        The StrategyRun
    """
    result = StrategyRun(send=alert, send_urgent=urgent)
    by_time_frame = {}
    for strategy, strategy_id in due:
        by_time_frame.setdefault(strategy.TIME_FRAME, []).append((strategy, strategy_id))

    for time_frame, group in sorted(by_time_frame.items()):
        names = ", ".join(sorted(strategy.NAME for strategy, _ in group))
        key = TimeFrameKey("run", time_frame)
        held = _held(group, positions)
        try:
            ran = _run_time_frame(conn, data_client, time_frame, group, names, watchlist=watchlist,
                                  positions=positions, context=context, now=now,
                                  calendar=calendar, profile=profile,
                                  error_watch=error_watch, fetch_watch=fetch_watch, check_watch=check_watch,
                                  result=result, market_data_plan=market_data_plan, held_only=held_only)
        except pyodbc.Error as error:
            if is_connection_error(error):
                raise
            problem = error
        except Exception as error:
            problem = error
        else:
            if ran:
                _watch(fetch_watch, key, True, f"The {time_frame} strategies run again.", bool(held), result)
            continue
        rollback_quietly(conn, f"the {time_frame} strategies")
        result.errors += 1
        message = with_held_note(f"Couldn't run the {time_frame} strategies ({names}): {type(problem).__name__}: "
                                 f"{problem}. The other time frames still run.", held)
        if _watch(fetch_watch, key, False, message, bool(held), result):
            signals_log.error(f"The {time_frame} strategies failed", exc_info=problem)
    return result

def _run_time_frame(conn, data_client, time_frame: str, group: list, names: str, *, watchlist: Watchlist,
                    positions: dict, context: RiskContext | None, now: datetime,
                    calendar: dict, profile: dict, error_watch: ErrorWatch,
                    fetch_watch: ChangeLog, check_watch: DataCheckWatch, result: StrategyRun,
                    market_data_plan: str, held_only: frozenset) -> bool:
    """Fetch one time frame's candles (and the market's, for the features), check them, and run its due strategies
    on them; adds to result and returns whether the strategies ran (False when the fetch failed)"""
    tickers_of = {strategy_id: _tickers(strategy_id, watchlist, positions, held_only) for _, strategy_id in group}
    tickers = sorted(set().union(*tickers_of.values()))
    held = _held(group, positions)
    lookback = max(strategy.LOOKBACK_WINDOW for strategy, _ in group)
    preferred = max(ml.feature_candles(strategy.ASSET_CLASS) for strategy, _ in group)
    wanted = sorted({*tickers, ml.MARKET_TICKER}) if tickers else []
    try:
        candles = get_candles(data_client, wanted, time_frame, lookback, profile, now, calendar, preferred=preferred)
    except FETCH_ERRORS as error:
        result.errors += 1
        message = with_held_note(f"Couldn't fetch {time_frame} candles for {names}: {type(error).__name__}: {error}. "
                                 "Those strategies skip until it works; exits still run.", held)
        if _watch(fetch_watch, TimeFrameKey("fetch", time_frame), False, message, bool(held), result):
            signals_log.warning(f"Couldn't fetch {time_frame} candles", exc_info=error)
        return False
    _watch(fetch_watch, TimeFrameKey("fetch", time_frame), True,
           f"{time_frame} candles are back; {names} {'runs' if len(group) == 1 else 'run'} again.", bool(held), result)
    market = _market_candles(candles, wanted, time_frame, result)
    read = lookback_only({ticker: candles[ticker] for ticker in tickers if ticker in candles}, time_frame, lookback,
                         profile, now, calendar)
    empty = _check_data(conn, read, time_frame, now, calendar, profile, result, fetch_watch, check_watch,
                        market_data_plan, held)
    for strategy, strategy_id in group:
        result.fetched[strategy.NAME] = tickers_of[strategy_id]
        bot = _bot_inputs(context, strategy_id, strategy.NAME, result)
        failed, clean = {}, set()
        for ticker in sorted(tickers_of[strategy_id] - empty):
            shares = positions.get((strategy_id, ticker), 0)
            try:
                own = read[ticker].tail(strategy.LOOKBACK_WINDOW).reset_index(drop=True).copy()
                signal = strategy.generate_signal(ticker, own, shares)
                if signal is not None and not isinstance(signal, Signal):
                    raise TypeError(f"generate_signal returned a {type(signal).__name__}. Expected a Signal or None")
            except Exception as error:
                failed[ticker] = f"{type(error).__name__}: {error}"
                signals_log.exception(f"{strategy.NAME} failed on {ticker}; its other tickers still run")
                continue
            clean.add(ticker)
            if signal is None or (signal.side == "sell" and shares == 0):
                continue
            inputs = ml.MarketInputs(ticker=ticker, time_frame=time_frame, holding_type=signal.holding_type,
                                     candles=candles[ticker], market_candles=market, bot=bot,
                                     watchlist_source=_source(ticker, watchlist), now=now, calendar=calendar,
                                     asset_class=strategy.ASSET_CLASS)
            features = ml.build_features(signal, inputs)
            result.errors += len(features.problems)
            result.candidates.append(Candidate(strategy.NAME, strategy_id, signal, features))
        result.errors += len(failed)
        was_open = any(key.strategy == strategy.NAME for key in error_watch.failing)
        holds = _held([(strategy, strategy_id)], positions)
        messages = error_watch.update(strategy.NAME, tickers_of[strategy_id], failed, clean, holds)
        blocked = sorted(holds & {key.ticker for key in error_watch.failing if key.strategy == strategy.NAME})
        _route(error_watch.urgent, strategy.NAME, was_open, messages, bool(blocked), result,
               f"{strategy.NAME} still fails on {', '.join(blocked)}, which it now holds: no sell signal for "
               f"{'it' if len(blocked) == 1 else 'them'} until it recovers.")
    return True
