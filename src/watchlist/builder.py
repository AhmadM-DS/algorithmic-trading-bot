"""
builder.py
Build the daily watchlist: screener hits first, then popular tickers up to the cap
"""

#Standard Library
from dataclasses import dataclass

#Local Imports
from logger import routine_log
from storage.events import SCREENED_EVENT, insert_bot_event
from storage.watchlist import (get_day_hits, get_inactive_tickers, get_popular_tickers,
                               get_screened_runs, get_ticker_states, insert_watchlist_hit, screened_detail,
                               set_ticker_active)
from watchlist.tradable import TICKER_NOT_TRADABLE

@dataclass(frozen=True)
class Watchlist:
    """One day's watchlist: its tickers, screener hits first, and which of them the screener found (the rest are the
    popular fill)"""
    tickers: tuple = ()
    screened: frozenset = frozenset()

    @classmethod
    def of(cls, tickers: list, hits: list) -> "Watchlist":
        """Return the watchlist of these tickers, screened where they're among the hits"""
        return cls(tuple(tickers), frozenset(hits) & frozenset(tickers))

    def hits(self) -> list:
        """Return the screener hits on the list, in their order on it"""
        return [ticker for ticker in self.tickers if ticker in self.screened]

@dataclass(frozen=True)
class Restored:
    """Today's watchlist rebuilt from what was saved, and the screener runs already done today (minutes after the
    open)"""
    watchlist: Watchlist
    runs: frozenset

def combine(screened: list, popular: list, inactive: set, max_tickers: int) -> list:
    """Return the final watchlist from screener hits and popular tickers

    Screener hits come first so they always get a slot. No repeats, nothing inactive.

    Parameters:
        screened (list): Today's screener hits
        popular (list): Tickers from get_popular_tickers, best first
        inactive (set): Tickers from get_inactive_tickers
        max_tickers (int): MAX_TICKERS from constants.py

    Returns:
        A list of at most max_tickers ticker symbols
    """
    final = []
    for ticker in screened + popular:
        if ticker not in final and ticker not in inactive:
            final.append(ticker)
    return final[:max_tickers]

def _switch_off_untradable(conn, tickers: list):
    """Set is_active = 0 at once for screener hits Alpaca can't trade that are still marked tradable

    A hit seen for the first time is saved with the default is_active = 1, so without this its flag would be
    wrong until the next day's sync.
    """
    states = get_ticker_states(conn)
    for ticker in tickers:
        if states.get(ticker):
            set_ticker_active(conn, ticker, False)
            insert_bot_event(conn, TICKER_NOT_TRADABLE, f"{ticker}: screener hit not in Alpaca's tradable list")

def build_watchlist(conn, screened: list, today, source: str, min_trades: int, max_tickers: int,
                    tradable: set | None = None, *, run_minute: int, screener_version: str,
                    earlier: Watchlist = Watchlist(), skipped: str = "") -> Watchlist:
    """Make today's watchlist after one screener run and save every hit of that run, plus a watchlist_screened row

    The earlier runs' hits on the list keep their places; this run's new hits come next, then popular tickers up to
    the cap, so a later run only pushes out popular tickers (6.6 D1). Only screener hits are saved to
    watchlist_history, never popular fills: popularity is ranked by days in watchlist_history, so saving fills would
    make a ticker rank itself higher. The watchlist_screened row records the run even when it found nothing, so a
    restart knows it ran (6.6 D2). Run tradable.sync_tradable first so saved tickers' is_active is current; tradable
    also keeps out a screener hit seen for the first time that Alpaca can't trade, gives its slot to the next popular
    ticker, and sets its is_active = 0 right away (with a bot_events row). Doesn't commit; the caller commits and
    sends the Discord message.

    Parameters:
        conn (Connection): An open database connection
        screened (list): This run's screener hits
        today (date): The New York trading date
        source (str): Which screener found the hits, e.g. "biggest-gainers"
        min_trades (int): MIN_TRADES_FOR_POPULAR from constants.py
        max_tickers (int): The most tickers on the list (MAX_TICKERS, or less after the API budget check)
        tradable (set | None): Alpaca's tradable symbols; None skips that filter
        run_minute (int): This run, in minutes after the open (SCREEN_RUN_MINUTES)
        screener_version (str): SCREENER_VERSION
        earlier (Watchlist): Today's list before this run; empty for the day's first
        skipped (str): The candidates the screen skipped, by cause (e.g. "yfinance 2"), for the run's record

    Returns:
        Today's Watchlist, screener hits first
    """
    inactive = get_inactive_tickers(conn)
    if tradable is not None:
        inactive |= {ticker for ticker in screened if ticker not in tradable}
    hits = earlier.hits() + [ticker for ticker in screened if ticker not in earlier.screened]
    popular = get_popular_tickers(conn, max_tickers, min_trades, before=today)
    final = combine(hits, popular, inactive, max_tickers)
    saved = sum(insert_watchlist_hit(conn, ticker, today, source, ticker in final, run_minute=run_minute,
                                     screener_version=screener_version) for ticker in screened)
    insert_bot_event(conn, SCREENED_EVENT, screened_detail(today, run_minute, len(screened), screener_version,
                                                     skipped))
    if tradable is not None:
        _switch_off_untradable(conn, [ticker for ticker in screened if ticker not in tradable])
    routine_log.info(f"Watchlist {today} run {run_minute}: {len(final)} tickers ({len(screened)} screened, "
                     f"{saved} hits saved, {len(screened) - saved} duplicates): {final}")
    return Watchlist.of(final, hits)

def restore_watchlist(conn, today, min_trades: int, max_tickers: int) -> Restored:
    """Rebuild today's watchlist from what today's runs saved, and say which runs are done

    Today's selected hits, each once in the order first saved, then the popular fill from days before today, so the
    list matches the one the last run left (screening again later in the day would find other gainers). With
    nothing saved today it's the popular fill alone, and no runs are done.

    Parameters:
        conn (Connection): An open database connection
        today (date): The New York trading date
        min_trades (int): MIN_TRADES_FOR_POPULAR from constants.py
        max_tickers (int): The most tickers on the list

    Returns:
        A Restored: today's Watchlist and the run minutes done today
    """
    selected = []
    for ticker, chosen in get_day_hits(conn, today):
        if chosen and ticker not in selected:
            selected.append(ticker)
    popular = get_popular_tickers(conn, max_tickers, min_trades, before=today)
    final = combine(selected, popular, get_inactive_tickers(conn), max_tickers)
    runs = get_screened_runs(conn, today)
    routine_log.info(f"Watchlist {today} restored: {len(final)} tickers, runs done {sorted(runs)}: {final}")
    return Restored(Watchlist.of(final, selected), runs)
