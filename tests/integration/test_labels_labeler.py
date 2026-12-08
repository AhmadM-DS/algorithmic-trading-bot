"""
test_labels_labeler.py
Integration tests for the shadow labeler: which buys it labels, once, what waits or is given up, and that one bad
buy or a data outage never writes a wrong label
"""

#Standard Library
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

#Third Party Libraries
from alpaca.common.exceptions import APIError
import pandas as pd
import pyodbc
import pytest
import requests

#Local Imports
from engine_samples import LIVE_PROFILE
from fill_samples import CommitCounter
from label_samples import add_position, add_shadow_buy, add_signal, add_strategy, set_label
from labels import label_alerts, label_shadow_buys
from logger import ChangeLog, signals_log

AFTER_CLOSE = datetime(2026, 12, 1, 21, 20, tzinfo=timezone.utc)
"""4:20 PM New York on the buys' day: every candle is in"""
GENERATED_DAY = AFTER_CLOSE.date()
"""The UTC date of the default buys' candle request"""

CALENDAR = {day.date(): {"open": pd.Timestamp(f"{day.date()} 09:30", tz="America/New_York").tz_convert("UTC"),
                         "close": pd.Timestamp(f"{day.date()} 16:00", tz="America/New_York").tz_convert("UTC")}
            for day in pd.bdate_range("2026-11-23", "2026-12-11")}

def bars(symbol: str, *rows, start: str = "2026-12-01 15:15") -> pd.DataFrame:
    """Alpaca-shaped 1Min bars from (open, high, low, close) rows, one minute apart from start (UTC)"""
    stamps = pd.date_range(start, periods=len(rows), freq="1min", tz="UTC")
    frame = pd.DataFrame({"symbol": symbol, "timestamp": stamps, "open": [r[0] for r in rows],
                          "high": [r[1] for r in rows], "low": [r[2] for r in rows], "close": [r[3] for r in rows],
                          "volume": 100.0, "trade_count": 1.0, "vwap": 1.0})
    return frame.set_index(["symbol", "timestamp"])

TARGET_HIT = ((100.0, 101.0, 99.5, 100.8), (100.8, 104.2, 100.5, 103.9))
"""Enters at 100.00, reaches the 104.00 target in the second minute"""

class Bars:
    """A data client that answers every bars request with the frames it was built with, or raises error (for every
    request, or only for requests starting on the UTC dates in refuse)"""

    def __init__(self, *frames, error: Exception | None = None, refuse=()):
        self.frames, self.error, self.refuse, self.requests = list(frames), error, set(refuse), []

    def get_stock_bars(self, request):
        self.requests.append(request)
        if self.error is not None and (not self.refuse or request.start.date() in self.refuse):
            raise self.error
        return SimpleNamespace(df=pd.concat(self.frames) if self.frames else pd.DataFrame())

def alpaca_error(status: int) -> APIError:
    """An Alpaca APIError with an HTTP status"""
    return APIError('{"message": "test"}', SimpleNamespace(response=SimpleNamespace(status_code=status), request=None))

class Alerts:
    """Keeps every alert"""

    def __init__(self):
        self.sent = []

    def __call__(self, message):
        self.sent.append(message)

def label(conn, client, now=AFTER_CLOSE, asset_classes=None, alerts=None, watch=None):
    """Run the labeler once with a 1-cent cost, the live profile and every strategy a stock strategy, and send its
    alerts through label_alerts as the job does (its commits counted, not made, so the test still rolls back; a
    CommitCounter given as conn is used as it is)"""
    conn = conn if isinstance(conn, CommitCounter) else CommitCounter(conn)
    run = label_shadow_buys(conn, client, CALENDAR, now, profile=LIVE_PROFILE,
                            asset_classes=asset_classes or {"momentum": "stock"}, cost_per_share=0.01, retry_days=3)
    for message in label_alerts(run, watch or ChangeLog(signals_log)):
        (alerts or Alerts())(message)
    return run

def exits(conn) -> dict:
    """{signal_id: label_exit} of every labeled signal"""
    rows = conn.execute("SELECT signal_id, label_exit FROM signals WHERE label_pnl IS NOT NULL").fetchall()
    return {row.signal_id: row.label_exit for row in rows}

def labels(conn) -> dict:
    """{signal_id: (label_pnl, label_source, label_version)} of every labeled signal"""
    rows = conn.execute("SELECT signal_id, label_pnl, label_source, label_version FROM signals "
                        "WHERE label_pnl IS NOT NULL").fetchall()
    return {row.signal_id: (row.label_pnl, row.label_source, row.label_version) for row in rows}

def statuses(conn) -> dict:
    """{signal_id: label_status} of every signal the labeler took off its list"""
    rows = conn.execute("SELECT signal_id, label_status FROM signals WHERE label_status IS NOT NULL").fetchall()
    return {row.signal_id: row.label_status for row in rows}

def events(conn, event_type: str) -> list:
    """The details of every bot_events row of event_type"""
    return [row.details for row in conn.execute("SELECT details FROM bot_events WHERE event_type = ? "
                                                "ORDER BY bot_event_id", event_type).fetchall()]

def test_shadow_buy_is_labeled_once_with_its_simulated_pnl(bot_conn):
    """Prove a shadow buy gets (exit - entry - 2 x cost) x its shadow size, marked simulated with the version, and a
    second run leaves it as it is"""
    strategy = add_strategy(bot_conn, mode="shadow")
    signal_id = add_shadow_buy(bot_conn, strategy, sized=3)

    first = label(bot_conn, Bars(bars("AAPL", *TARGET_HIT)))
    second = label(bot_conn, Bars(bars("AAPL", (100.0, 100.1, 90.0, 90.0))))

    assert labels(bot_conn) == {signal_id: (Decimal("11.9400"), "simulated", "1.1.0")}
    assert exits(bot_conn) == {signal_id: "take_profit"}
    assert (first.labeled, second.labeled) == (1, 0)

@pytest.mark.parametrize("assignments", ["label_exit = 'trailing_stop', label_pnl = 1",
                                         "label_exit = 'take_profit'"])
def test_label_exit_is_one_of_the_walks_exits_and_needs_a_label(bot_conn, assignments):
    """Prove the database refuses an exit the walk never gives and an exit with no label (migration 018)"""
    strategy = add_strategy(bot_conn, mode="shadow")
    signal_id = add_shadow_buy(bot_conn, strategy)

    with pytest.raises(pyodbc.IntegrityError):
        bot_conn.execute(f"UPDATE signals SET {assignments} WHERE signal_id = ?", signal_id)

def test_buy_with_no_risk_decision_counts_one_share(bot_conn):
    """Prove a shadow buy with no saved size is labeled as 1 share"""
    strategy = add_strategy(bot_conn, mode="shadow")
    signal_id = add_shadow_buy(bot_conn, strategy, sized=None)

    label(bot_conn, Bars(bars("AAPL", *TARGET_HIT)))

    assert labels(bot_conn)[signal_id][0] == Decimal("3.9800")

def test_live_buys_sells_and_other_skips_are_left_alone(bot_conn):
    """Prove only shadow buys are labeled: a live buy keeps its actual label in the view, a sell and a buy skipped
    for another reason get nothing"""
    strategy = add_strategy(bot_conn)
    live = add_signal(bot_conn, strategy)
    add_position(bot_conn, strategy, live, realized_pnl="5")
    add_signal(bot_conn, strategy, side="sell")
    add_signal(bot_conn, strategy, skip_reasons=("max_positions",))

    run = label(bot_conn, Bars(bars("AAPL", *TARGET_HIT)))

    assert (labels(bot_conn), run.labeled) == ({}, 0)

def test_buy_without_enough_candles_waits_for_the_next_run(bot_conn):
    """Prove a buy whose day isn't over and that hit nothing yet stays unlabeled, with nothing recorded"""
    strategy = add_strategy(bot_conn, mode="shadow")
    add_shadow_buy(bot_conn, strategy)
    midday = datetime(2026, 12, 1, 15, 20, tzinfo=timezone.utc)

    run = label(bot_conn, Bars(bars("AAPL", (100.0, 100.5, 99.5, 100.2))), now=midday)

    assert (labels(bot_conn), run.waiting, statuses(bot_conn)) == ({}, 1, {})

def test_buy_still_unlabeled_after_the_retry_days_is_given_up_once(bot_conn):
    """Prove a buy that can't be labeled for LABEL_RETRY_DAYS is recorded once and never tried again"""
    strategy = add_strategy(bot_conn, mode="shadow")
    signal_id = add_shadow_buy(bot_conn, strategy)
    later = AFTER_CLOSE + timedelta(days=4)

    first = label(bot_conn, Bars(), now=later)
    second = label(bot_conn, Bars(), now=later + timedelta(days=1))

    assert (first.given_up, second.given_up, second.waiting) == (1, 0, 0)
    assert statuses(bot_conn) == {signal_id: "given_up"}
    assert len(events(bot_conn, "shadow_label_given_up")) == 1 and str(signal_id) in events(bot_conn, "shadow_label_given_up")[0]

@pytest.mark.parametrize("holding_type, asset_class", [("swing", "stock"), ("day", "option")])
def test_swing_and_option_buys_are_skipped_with_a_note_once(bot_conn, holding_type, asset_class):
    """Prove a buy with no exit rule for its holding type, or not a stock, is noted once and never labeled"""
    strategy = add_strategy(bot_conn, mode="shadow")
    add_shadow_buy(bot_conn, strategy, holding_type=holding_type)

    first = label(bot_conn, Bars(bars("AAPL", *TARGET_HIT)), asset_classes={"momentum": asset_class})
    second = label(bot_conn, Bars(bars("AAPL", *TARGET_HIT)), asset_classes={"momentum": asset_class})

    assert (labels(bot_conn), first.skipped, second.skipped) == ({}, 1, 0)
    assert list(statuses(bot_conn).values()) == ["skipped"]

def test_buy_of_a_strategy_not_loaded_waits_instead_of_guessing_its_asset_class(bot_conn):
    """Prove a buy whose strategy isn't loaded (asset class unknown) isn't labeled; it waits like a missing candle"""
    strategy = add_strategy(bot_conn, mode="shadow")
    add_shadow_buy(bot_conn, strategy)

    run = label(bot_conn, Bars(bars("AAPL", *TARGET_HIT)), asset_classes={"other": "stock"})

    assert (labels(bot_conn), run.waiting) == ({}, 1)

def test_buy_fired_after_the_close_time_is_skipped_at_once(bot_conn):
    """Prove a buy fired after the bot's end-of-day close time (no candle to walk) is noted once, not retried"""
    strategy = add_strategy(bot_conn, mode="shadow")
    add_shadow_buy(bot_conn, strategy, generated_at=datetime(2026, 12, 1, 20, 52, 4, tzinfo=timezone.utc))

    run = label(bot_conn, Bars(bars("AAPL", *TARGET_HIT)))

    assert (run.skipped, run.waiting, list(statuses(bot_conn).values())) == (1, 0, ["skipped"])

def test_one_unreadable_buy_is_alerted_once_and_the_others_are_labeled(bot_conn):
    """Prove a buy whose candles can't be read is skipped (alerted once over two runs) and the rest still label"""
    strategy = add_strategy(bot_conn, mode="shadow")
    bad, good = add_shadow_buy(bot_conn, strategy, ticker="MSFT"), add_shadow_buy(bot_conn, strategy)
    client = Bars(bars("AAPL", *TARGET_HIT), bars("MSFT", (100.0, float("nan"), float("nan"), float("nan"))))
    alerts, watch = Alerts(), ChangeLog(signals_log)

    first = label(bot_conn, client, alerts=alerts, watch=watch)
    label(bot_conn, client, alerts=alerts, watch=watch)

    assert set(labels(bot_conn)) == {good}
    assert first.errors == 1
    assert len([message for message in alerts.sent if "MSFT" in message]) == 1
    assert bad not in labels(bot_conn)

def test_data_outage_stops_the_run_and_writes_nothing(bot_conn):
    """Prove a failed candle request is raised for the job to retry, and no label or note is written"""
    strategy = add_strategy(bot_conn, mode="shadow")
    add_shadow_buy(bot_conn, strategy)

    with pytest.raises(requests.exceptions.ConnectionError):
        label(bot_conn, Bars(error=requests.exceptions.ConnectionError("no route to Alpaca")))

    assert (labels(bot_conn), statuses(bot_conn)) == ({}, {})

def test_buys_of_one_day_share_one_request(bot_conn):
    """Prove every ticker of one trading day comes in a single candle request"""
    strategy = add_strategy(bot_conn, mode="shadow")
    add_shadow_buy(bot_conn, strategy)
    add_shadow_buy(bot_conn, strategy, ticker="MSFT")
    client = Bars(bars("AAPL", *TARGET_HIT), bars("MSFT", *TARGET_HIT))

    run = label(bot_conn, client)

    assert (run.labeled, len(client.requests)) == (2, 1)

NEXT_DAY = datetime(2026, 12, 2, 15, 15, 7, tzinfo=timezone.utc)
"""10:15:07 New York the day after the first buys"""

def test_one_days_refused_request_doesnt_stop_the_next_day(bot_conn):
    """Prove a day whose candle request Alpaca refuses (a 4xx) or can't be read fails only that day's buys: the next
    day still labels, and the refused day's buy is counted, named in the alert and given up after
    LABEL_RETRY_DAYS"""
    strategy = add_strategy(bot_conn, mode="shadow")
    old = add_shadow_buy(bot_conn, strategy, ticker="MSFT")
    new = add_shadow_buy(bot_conn, strategy, generated_at=NEXT_DAY)

    for error in (alpaca_error(422), ValueError("bad frame")):
        alerts = Alerts()
        client = Bars(bars("AAPL", *TARGET_HIT, start="2026-12-02 15:15"), error=error, refuse={GENERATED_DAY})
        run = label(bot_conn, client, now=AFTER_CLOSE + timedelta(days=1), alerts=alerts)
        assert (set(labels(bot_conn)), run.errors) == ({new}, 1)
        assert len(alerts.sent) == 1 and f"{old} (momentum MSFT)" in alerts.sent[0]
    later = label(bot_conn, Bars(error=alpaca_error(422), refuse={GENERATED_DAY}),
                  now=AFTER_CLOSE + timedelta(days=4))

    assert later.given_up == 1 and statuses(bot_conn) == {old: "given_up"}

@pytest.mark.parametrize("status", [429, 500, 503])
def test_alpaca_outage_status_still_stops_the_run(bot_conn, status):
    """Prove an Alpaca answer that means an outage (429, 5xx) stops the run for the job to retry"""
    strategy = add_strategy(bot_conn, mode="shadow")
    add_shadow_buy(bot_conn, strategy)

    with pytest.raises(APIError):
        label(bot_conn, Bars(error=alpaca_error(status)))

def test_failures_alert_once_per_cause_listing_the_buys_and_once_when_fixed(bot_conn):
    """Prove many buys failing for one cause send one alert naming them all, nothing on the next run, and one
    recovery once they label"""
    strategy = add_strategy(bot_conn, mode="shadow")
    first, second = add_shadow_buy(bot_conn, strategy), add_shadow_buy(bot_conn, strategy, ticker="MSFT")
    unreadable = (100.0, float("nan"), float("nan"), float("nan"))
    broken = Bars(bars("AAPL", unreadable), bars("MSFT", unreadable))
    alerts, watch = Alerts(), ChangeLog(signals_log)

    label(bot_conn, broken, alerts=alerts, watch=watch)
    label(bot_conn, broken, alerts=alerts, watch=watch)
    failing = list(alerts.sent)
    label(bot_conn, Bars(bars("AAPL", *TARGET_HIT), bars("MSFT", *TARGET_HIT)), alerts=alerts, watch=watch)

    assert len(failing) == 1 and str(first) in failing[0] and str(second) in failing[0]
    assert len(alerts.sent) == 2 and "work again" in alerts.sent[1]
    assert set(labels(bot_conn)) == {first, second}

class FailsOnce(CommitCounter):
    """A CommitCounter whose cursor statement starting with sql fails the first time it runs"""

    def __init__(self, conn, sql, error):
        super().__init__(conn)
        self.sql, self.error = sql, error

    def cursor(self):
        return _Cursor(self, self._conn.cursor())

class _Cursor:
    """A real cursor that raises its connection's error once"""

    def __init__(self, owner: FailsOnce, cursor):
        self.owner, self.real = owner, cursor

    def execute(self, sql, *params):
        if self.owner.error is not None and sql.startswith(self.owner.sql):
            error, self.owner.error = self.owner.error, None
            raise error
        self.real.execute(sql, *params)
        return self

    def __getattr__(self, name):
        return getattr(self.real, name)

def test_database_error_on_one_buy_rolls_it_back_and_the_others_still_label(bot_conn):
    """Prove a refused save on one buy (not a lost connection) is rolled back and counted, each other buy is saved
    and committed on its own, and a lost connection still stops the run"""
    strategy = add_strategy(bot_conn, mode="shadow")
    first, second = add_shadow_buy(bot_conn, strategy), add_shadow_buy(bot_conn, strategy, ticker="MSFT")
    denied = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'signals'")
    conn = FailsOnce(bot_conn, "UPDATE signals", denied)

    run = label(conn, Bars(bars("AAPL", *TARGET_HIT), bars("MSFT", *TARGET_HIT)))

    assert (set(labels(bot_conn)), run.labeled, run.errors) == ({second}, 1, 1)
    assert (conn.commits, conn.rollbacks) == (1, 1)
    lost = FailsOnce(bot_conn, "UPDATE signals", pyodbc.OperationalError("08S01", "Communication link failure"))
    with pytest.raises(pyodbc.OperationalError):
        label(lost, Bars(bars("AAPL", *TARGET_HIT)))

def test_unreadable_buy_older_than_the_retry_days_is_given_up(bot_conn):
    """Prove a buy whose candles stay unreadable is given up once it's older than LABEL_RETRY_DAYS"""
    strategy = add_strategy(bot_conn, mode="shadow")
    add_shadow_buy(bot_conn, strategy)

    run = label(bot_conn, Bars(bars("AAPL", (100.0, float("nan"), float("nan"), float("nan")))),
                now=AFTER_CLOSE + timedelta(days=4))

    assert (run.errors, run.given_up, list(statuses(bot_conn).values())) == (1, 1, ["given_up"])

def test_buys_of_two_days_get_one_request_each_from_their_own_first_candle(bot_conn):
    """Prove each trading day is its own request, starting at that day's first buy and labeled from its own
    candles"""
    strategy = add_strategy(bot_conn, mode="shadow")
    first, second = add_shadow_buy(bot_conn, strategy), add_shadow_buy(bot_conn, strategy, generated_at=NEXT_DAY)
    client = Bars(bars("AAPL", *TARGET_HIT), bars("AAPL", (50.0, 50.1, 40.0, 41.0), start="2026-12-02 15:15"))

    label(bot_conn, client, now=AFTER_CLOSE + timedelta(days=1))

    starts = [request.start for request in client.requests]
    assert starts == [datetime(2026, 12, 1, 15, 15), datetime(2026, 12, 2, 15, 15)]
    assert labels(bot_conn)[first][0] == Decimal("11.9400")
