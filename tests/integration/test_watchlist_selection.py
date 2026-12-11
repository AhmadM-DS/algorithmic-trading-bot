"""
test_watchlist_selection.py
Integration tests for picking popular tickers and building the watchlist
"""

#Standard Library
from datetime import date, timedelta

#Local Imports
from storage.watchlist import get_popular_tickers, get_inactive_tickers
from watchlist.builder import build_watchlist, restore_watchlist
from watchlist import Watchlist

DAY_1 = date(2026, 10, 1)
RUN_0 = {"run_minute": 0, "screener_version": "1.0.0"}

def add_ticker(conn, ticker, days, pnls=(), is_active=1):
    """A ticker that appeared in the screener on `days` days and has closed trades with `pnls`"""
    ticker_id = conn.execute("INSERT INTO tickers (ticker, first_seen, is_active) OUTPUT INSERTED.ticker_id "
                             "VALUES (?, ?, ?)", (ticker, DAY_1, is_active)).fetchone()[0]
    for d in range(days):
        conn.execute("INSERT INTO watchlist_history ([date], [source], selected, ticker_id) VALUES (?, 'g', 1, ?)",
                     (DAY_1 + timedelta(days=d), ticker_id))
    strategy_id = conn.execute("SELECT TOP 1 strategy_id FROM strategies").fetchone()[0]
    for pnl in pnls:
        conn.execute("INSERT INTO positions (time_frame, holding_type, opened_at, closed_at, [status], entry_quantity, "
                     "avg_entry_price, realized_pnl, exit_reason, strategy_id, ticker_id) "
                     "VALUES ('15Min', 'day', '2026-10-01', '2026-10-01', 'closed', 1, 1, ?, 'take_profit', ?, ?)",
                     (pnl, strategy_id, ticker_id))

def set_override(admin_conn, ticker, value):
    """fill_override can only be changed as admin, so step out of the bot user and back"""
    admin_conn.execute("REVERT;")
    admin_conn.execute("UPDATE tickers SET fill_override = ? WHERE ticker = ?", (value, ticker))
    admin_conn.execute("EXECUTE AS USER = 'test_bot';")

def test_ranked_by_days_appeared(bot_conn):
    """Rank tickers by the days they appeared"""
    add_ticker(bot_conn, "FEW", 2)
    add_ticker(bot_conn, "MANY", 5)
    assert get_popular_tickers(bot_conn, 20, 3) == ["MANY", "FEW"]

def test_one_lucky_trade_does_not_break_ties(bot_conn):
    """Break no tie on one lucky trade"""
    add_ticker(bot_conn, "AAA", 2)
    add_ticker(bot_conn, "LUCKY", 2, pnls=[100])
    assert get_popular_tickers(bot_conn, 20, 3) == ["AAA", "LUCKY"]

def test_profitable_trades_break_ties_after_min_trades(bot_conn):
    """Break ties by profitable trades once a ticker has the minimum trades"""
    add_ticker(bot_conn, "AAA", 2, pnls=[5, -1, -1])
    add_ticker(bot_conn, "ZZZ", 2, pnls=[1, 1, 1])
    assert get_popular_tickers(bot_conn, 20, 3) == ["ZZZ", "AAA"]

def test_net_loss_after_min_trades_is_blacklisted(bot_conn):
    """Blacklist a net loser once it has the minimum trades"""
    add_ticker(bot_conn, "LOSER", 9, pnls=[5, -20, -1])
    add_ticker(bot_conn, "OK", 1)
    assert get_popular_tickers(bot_conn, 20, 3) == ["OK"]

def test_net_loss_before_min_trades_is_not_blacklisted(bot_conn):
    """Keep a net loser before it has the minimum trades"""
    add_ticker(bot_conn, "EARLY", 2, pnls=[-50])
    assert get_popular_tickers(bot_conn, 20, 3) == ["EARLY"]

def test_manual_blacklist_and_allow(bot_conn):
    """Follow the admin's blacklist and allow overrides"""
    add_ticker(bot_conn, "FORCED", 5, pnls=[50, 50, 50])
    add_ticker(bot_conn, "SAVED", 3, pnls=[-10, -10, -10])
    set_override(bot_conn, "FORCED", 0)
    set_override(bot_conn, "SAVED", 1)
    assert get_popular_tickers(bot_conn, 20, 3) == ["SAVED"]

def test_inactive_left_out(bot_conn):
    """Leave inactive tickers out of the popular list and return them"""
    add_ticker(bot_conn, "DEAD", 7, is_active=0)
    add_ticker(bot_conn, "LIVE", 1)
    assert get_popular_tickers(bot_conn, 20, 3) == ["LIVE"]
    assert get_inactive_tickers(bot_conn) == {"DEAD"}

def test_limit(bot_conn):
    """Return no more popular tickers than the limit"""
    for i in range(5):
        add_ticker(bot_conn, f"T{i}", i + 1)
    assert len(get_popular_tickers(bot_conn, 3, 3)) == 3

def test_build_watchlist_screener_first_and_saves_hits(bot_conn):
    """Put screener hits first, then popular tickers, and save the hits"""
    add_ticker(bot_conn, "GME", 5)
    add_ticker(bot_conn, "AMC", 3)
    final = build_watchlist(bot_conn, ["KTTA", "GME"], date(2026, 11, 2), "biggest-gainers", 3, 3, **RUN_0)
    assert final.tickers == ("KTTA", "GME", "AMC")
    hits = bot_conn.execute("SELECT t.ticker, wh.selected FROM watchlist_history wh JOIN tickers t "
                            "ON t.ticker_id = wh.ticker_id WHERE wh.[date] = '2026-11-02' ORDER BY t.ticker").fetchall()
    assert [(h.ticker, h.selected) for h in hits] == [("GME", True), ("KTTA", True)]

def test_build_watchlist_hit_over_cap_saved_as_not_selected(bot_conn):
    """Save a hit over the cap as not selected"""
    final = build_watchlist(bot_conn, ["A", "B", "C"], date(2026, 11, 2), "biggest-gainers", 3, 2, **RUN_0)
    assert final.tickers == ("A", "B")
    selected = bot_conn.execute("SELECT t.ticker FROM watchlist_history wh JOIN tickers t ON t.ticker_id = wh.ticker_id "
                                "WHERE wh.selected = 0").fetchall()
    assert [r.ticker for r in selected] == ["C"]

def test_build_watchlist_twice_same_day(bot_conn, caplog):
    """Save a day's hits once when the watchlist is built twice"""
    caplog.set_level("INFO", logger="routine")
    build_watchlist(bot_conn, ["KTTA"], date(2026, 11, 2), "biggest-gainers", 3, 20, **RUN_0)
    build_watchlist(bot_conn, ["KTTA"], date(2026, 11, 2), "biggest-gainers", 3, 20, **RUN_0)
    assert "0 hits saved, 1 duplicates" in caplog.text

def test_popular_ranking_counts_only_days_before_the_given_day(bot_conn):
    """Rank by screener days before `before`, so a hit saved today can't move a ticker up"""
    add_ticker(bot_conn, "AAA", 2)
    add_ticker(bot_conn, "BBB", 3)

    ranked = get_popular_tickers(bot_conn, 20, 3, before=DAY_1 + timedelta(days=2))

    assert (ranked, get_popular_tickers(bot_conn, 20, 3)) == (["AAA", "BBB"], ["BBB", "AAA"])

def test_popular_ranking_leaves_out_a_ticker_seen_only_from_the_given_day(bot_conn):
    """Leave out a ticker whose only screener days are on or after `before`"""
    add_ticker(bot_conn, "OLD", 1)
    ticker_id = bot_conn.execute("INSERT INTO tickers (ticker, first_seen) OUTPUT INSERTED.ticker_id "
                                 "VALUES ('NEW', ?)", (DAY_1,)).fetchone()[0]
    bot_conn.execute("INSERT INTO watchlist_history ([date], [source], selected, ticker_id) VALUES (?, 'g', 1, ?)",
                     (DAY_1 + timedelta(days=5), ticker_id))

    assert get_popular_tickers(bot_conn, 20, 3, before=DAY_1 + timedelta(days=5)) == ["OLD"]

def test_restored_watchlist_matches_the_one_built_that_day(bot_conn):
    """Rebuild after a restart the same list the open built: hits first, then the same popular fill"""
    add_ticker(bot_conn, "GME", 5)
    add_ticker(bot_conn, "AMC", 3)
    add_ticker(bot_conn, "BB", 1)
    today = date(2026, 11, 2)
    built = build_watchlist(bot_conn, ["KTTA", "AMC"], today, "biggest-gainers", 3, 3, **RUN_0)

    restored = restore_watchlist(bot_conn, today, 3, 3).watchlist

    assert restored == built
    assert restored.tickers == ("KTTA", "AMC", "GME")

def test_restored_watchlist_keeps_the_screener_order(bot_conn):
    """Keep today's hits in the order they were saved, not by name"""
    today = date(2026, 11, 2)
    build_watchlist(bot_conn, ["ZZZ", "AAA"], today, "biggest-gainers", 3, 5, **RUN_0)

    assert restore_watchlist(bot_conn, today, 3, 5).watchlist.tickers == ("ZZZ", "AAA")

def test_restored_list_is_the_popular_fill_when_nothing_ran_today(bot_conn):
    """Give the popular fill and no runs when nothing was screened today, so the caller screens"""
    add_ticker(bot_conn, "GME", 5)

    restored = restore_watchlist(bot_conn, date(2026, 11, 2), 3, 3)

    assert (restored.watchlist, restored.runs) == (Watchlist(("GME",), frozenset()), frozenset())

def test_restored_watchlist_leaves_out_a_hit_that_was_not_selected(bot_conn):
    """Leave out a hit saved as not selected (over the cap), as the open did"""
    today = date(2026, 11, 2)
    build_watchlist(bot_conn, ["A", "B", "C"], today, "biggest-gainers", 3, 2, **RUN_0)

    assert restore_watchlist(bot_conn, today, 3, 2).watchlist.tickers == ("A", "B")

def test_built_watchlist_names_the_screener_hits_on_it(bot_conn):
    """Name the hits that made the list as screened: not the popular fill, nor a hit over the cap"""
    add_ticker(bot_conn, "GME", 5)

    final = build_watchlist(bot_conn, ["A", "B", "C"], date(2026, 11, 2), "biggest-gainers", 3, 2, **RUN_0)
    with_fill = build_watchlist(bot_conn, ["D"], date(2026, 11, 3), "biggest-gainers", 3, 2, **RUN_0)

    assert (final.screened, with_fill.tickers, with_fill.screened) == ({"A", "B"}, ("D", "GME"), {"D"})

def test_hit_alpaca_cannot_trade_is_not_screened(bot_conn):
    """Leave a hit kept off the list (Alpaca can't trade it) out of the screened tickers"""
    final = build_watchlist(bot_conn, ["ZZZQ", "KTTA"], date(2026, 11, 9), "biggest-gainers", 3, 20,
                            tradable={"KTTA"}, **RUN_0)

    assert final.screened == {"KTTA"}

def test_restored_watchlist_names_the_same_screener_hits(bot_conn):
    """Give back after a restart the hits the open screened, and not the popular fill"""
    add_ticker(bot_conn, "GME", 5)
    today = date(2026, 11, 2)
    build_watchlist(bot_conn, ["A", "B", "C"], today, "biggest-gainers", 3, 3, **RUN_0)

    restored = restore_watchlist(bot_conn, today, 3, 4).watchlist

    assert (restored.tickers, restored.screened) == (("A", "B", "C", "GME"), {"A", "B", "C"})

def saved_hits(conn, day):
    """(ticker, run_minute, selected) of each hit saved on day, in save order"""
    rows = conn.execute("SELECT t.ticker, wh.run_minute, wh.selected FROM watchlist_history wh JOIN tickers t "
                        "ON t.ticker_id = wh.ticker_id WHERE wh.[date] = ? ORDER BY wh.watchlist_history_id",
                        (day,)).fetchall()
    return [(row.ticker, row.run_minute, bool(row.selected)) for row in rows]

def test_later_run_keeps_earlier_hits_first_and_pushes_out_popular(bot_conn):
    """Keep the open's hits in their places, add the later run's new hits next, and cut the popular fill"""
    add_ticker(bot_conn, "GME", 5)
    add_ticker(bot_conn, "AMC", 3)
    today = date(2026, 11, 2)
    opening = build_watchlist(bot_conn, ["A"], today, "biggest-gainers", 3, 3, **RUN_0)

    later = build_watchlist(bot_conn, ["B", "A"], today, "biggest-gainers", 3, 3, earlier=opening, run_minute=15,
                            screener_version="1.0.0")

    assert (opening.tickers, later.tickers, later.screened) == (("A", "GME", "AMC"), ("A", "B", "GME"), {"A", "B"})

def test_each_run_saves_every_hit_it_found(bot_conn):
    """Save a later run's hits with its run, a repeat of an earlier hit included"""
    today = date(2026, 11, 2)
    opening = build_watchlist(bot_conn, ["A"], today, "biggest-gainers", 3, 2, **RUN_0)

    build_watchlist(bot_conn, ["B", "A", "C"], today, "biggest-gainers", 3, 2, earlier=opening, run_minute=15,
                    screener_version="1.0.0")

    assert saved_hits(bot_conn, today) == [("A", 0, True), ("B", 15, True), ("A", 15, True), ("C", 15, False)]

def test_a_hit_cut_by_the_cap_stays_off_in_a_later_run(bot_conn):
    """Leave an earlier hit the cap cut off the list, so earlier hits never change places"""
    today = date(2026, 11, 2)
    opening = build_watchlist(bot_conn, ["A", "B"], today, "biggest-gainers", 3, 1, **RUN_0)

    later = build_watchlist(bot_conn, [], today, "biggest-gainers", 3, 1, earlier=opening, run_minute=15,
                            screener_version="1.0.0")

    assert later.tickers == ("A",)

def test_restored_runs_include_one_that_found_nothing(bot_conn):
    """Give back every run done today, one with no hits included, so a restart doesn't screen it again"""
    today = date(2026, 11, 2)
    opening = build_watchlist(bot_conn, [], today, "biggest-gainers", 3, 3, **RUN_0)
    build_watchlist(bot_conn, ["A"], today, "biggest-gainers", 3, 3, earlier=opening, run_minute=15,
                    screener_version="1.0.0")

    assert restore_watchlist(bot_conn, today, 3, 3).runs == {0, 15}

def test_restored_runs_leave_out_other_days(bot_conn):
    """Count only today's runs"""
    build_watchlist(bot_conn, ["A"], date(2026, 11, 2), "biggest-gainers", 3, 3, **RUN_0)

    assert restore_watchlist(bot_conn, date(2026, 11, 3), 3, 3).runs == frozenset()

def test_restored_watchlist_after_two_runs_matches_the_one_built(bot_conn):
    """Rebuild after a restart the list the later run left: each hit once, in the order first found"""
    add_ticker(bot_conn, "GME", 5)
    today = date(2026, 11, 2)
    opening = build_watchlist(bot_conn, ["A"], today, "biggest-gainers", 3, 4, **RUN_0)
    later = build_watchlist(bot_conn, ["B", "A"], today, "biggest-gainers", 3, 4, earlier=opening, run_minute=15,
                            screener_version="1.0.0")

    assert restore_watchlist(bot_conn, today, 3, 4).watchlist == later

def test_a_run_saves_its_screener_version(bot_conn):
    """Save the screener version that picked the hits"""
    build_watchlist(bot_conn, ["A"], date(2026, 11, 2), "biggest-gainers", 3, 3, run_minute=0,
                    screener_version="2.0.0")

    assert bot_conn.execute("SELECT screener_version FROM watchlist_history").fetchone()[0] == "2.0.0"

def test_an_unreadable_run_record_is_left_out(bot_conn):
    """Skip a watchlist_screened detail that can't be read and keep the others, so only that run screens again"""
    today = date(2026, 11, 2)
    build_watchlist(bot_conn, ["A"], today, "biggest-gainers", 3, 3, **RUN_0)
    bot_conn.execute("INSERT INTO bot_events (event_type, details) VALUES ('watchlist_screened', '2026-11-02 run x')")

    assert restore_watchlist(bot_conn, today, 3, 3).runs == {0}
