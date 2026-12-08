"""
cycle_samples.py
Shared helpers for the engine cycle's integration tests: one tick's inputs, a connection that can
fail on a statement, test-only strategies and brokers, and readers for what the cycle saved
"""

#Standard Library
from datetime import datetime, timedelta

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from engine import CycleInputs, CycleState
from engine_samples import CALENDAR, LIVE_PROFILE, Buyer, FakeDataClient, Seller, TradingBroker, ny
from execution.broker import BrokerUnavailable
from exit_samples import bracket_position
from fill_samples import FailingConnection, FailingCursor
from ml import PassAll
from risk_samples import FakeBroker, add_strategy
from watchlist import Watchlist

NOW = ny("2026-11-25 10:15:30").to_pydatetime()
"""30 seconds after the 10:00-10:15 candle closed, so a 15Min strategy is due even with no memory"""

@pytest.fixture(autouse=True)
def criticals(monkeypatch):
    """Keep the alerts place_order and close_position send themselves, so no test posts to Discord"""
    sent = []
    monkeypatch.setattr("execution.orders.send_critical", sent.append)
    monkeypatch.setattr("exits.close.send_critical", sent.append)
    monkeypatch.setattr("exits.sweep.send_critical", sent.append)
    return sent

PROBE_DENIED = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'orders'")
"""What a probe whose order insert is refused raises (inputs(probe_error=...))"""

PREVIOUS_CLOSE = ny("2026-11-25 10:00")
"""The candle before NOW's: strategies that ran on it are due again at NOW"""

def seen_before() -> CycleState:
    """A cycle state that already ran every test strategy on the 10:00 candle, as a running bot would have"""
    names = ("recorder", "buyer", "alpha", "swinger", "seller", "ghost", "other", "faulty")
    return CycleState(last_candle={name: PREVIOUS_CLOSE for name in names})

class CycleConnection(FailingConnection):
    """The test connection as the cycle sees it: commits counted, close recorded (never made), and optionally a
    statement that fails"""

    def __init__(self, conn, sql="never runs", error=None):
        super().__init__(conn, sql, error)
        self.closed = 0

    def close(self):
        self.closed += 1

class ProbeSavepoint:
    """The orders probe's own connection in a cycle test: the test's one transaction behind a savepoint, so its
    rollback undoes only the probe; commits counted and never made, close does nothing; with error, its order
    insert raises it"""

    def __init__(self, conn, error=None):
        self._conn, self.error = conn, error
        self.commits = 0
        self.timeout = None
        self.autocommit = False
        conn.execute("SAVE TRANSACTION orders_probe;")

    def _check(self, sql):
        if self.error is not None and sql.lstrip().startswith("INSERT INTO orders"):
            raise self.error

    def execute(self, sql, *params):
        self._check(sql)
        return self._conn.execute(sql, *params)

    def cursor(self):
        return FailingCursor(self._conn.cursor(), self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self._conn.execute("ROLLBACK TRANSACTION orders_probe;")

    def close(self):
        pass

class Opener:
    """A cycle's connect: the cycle's connection on the first call, a ProbeSavepoint on each later one (over
    probe_conn if given, else the cycle's connection)"""

    def __init__(self, conn, probe_error=None, probe_conn=None):
        self.conn, self.probe_error = conn, probe_error
        self.probe_conn = probe_conn or conn
        self.opened = False
        self.probes = []

    def __call__(self):
        if not self.opened:
            self.opened = True
            return self.conn
        probe = ProbeSavepoint(self.probe_conn, self.probe_error)
        self.probes.append(probe)
        return probe

class Notes:
    """Stands in for notifications.send: keeps every (kind, message), and in routed every (kind, message, asset)"""

    def __init__(self):
        self.sent = []
        self.routed = []

    def send(self, kind, message, asset=None):
        self.sent.append((kind, message))
        self.routed.append((kind, message, asset))
        return True

def inputs(conn, runnable, *, now=NOW, broker=None, notes=None, retries=None, connect=None, data_client=None,
           watchlist=("AAPL",), profile=LIVE_PROFILE, buy_order="strategy_priority",
           strategy_priority=(), market_data_plan="live", entry_model=None, screened=(),
           probe_error=None) -> CycleInputs:
    """One tick's inputs at NOW with AAPL on the watchlist (and pass_all in the entry slot unless entry_model is given);
    unless connect is given, the orders probe gets a ProbeSavepoint whose order insert raises probe_error if given"""
    return CycleInputs(trading_client=object(), data_client=data_client or FakeDataClient("AAPL"),
                       broker=broker or FakeBroker(), calendar=CALENDAR,
                       watchlist=Watchlist(tuple(watchlist), frozenset(screened)),
                       runnable=runnable, now=now, git_commit="a" * 40,
                       profile=profile, trading_mode="PAPER", notify=(notes or Notes()).send,
                       connect=connect or Opener(conn, probe_error),
                       retry=(lambda: retries.append(1) or 0) if retries is not None else (lambda: 0),
                       buy_order=buy_order, strategy_priority=tuple(strategy_priority),
                       market_data_plan=market_data_plan, entry_model=entry_model or PassAll())

def priced(*tickers) -> FakeDataClient:
    """Bars for tickers and a fresh $3.00 trade for each (Buyer's entry is the last close, $3.00)"""
    return FakeDataClient(*tickers, prices={ticker: 3.0 for ticker in tickers},
                          traded_at=NOW - timedelta(seconds=5))

class Alpha(Buyer):
    """Test-only strategy: Buyer under a name that sorts first"""
    NAME = "alpha"

class Swinger(Buyer):
    """Test-only strategy: Buyer with swing signals, which have no rules yet, so reviewing one raises"""
    NAME = "swinger"
    DEFAULT_HOLDING_TYPE = "swing"

def saved_signals(conn) -> list:
    """Every saved signal as (strategy, side, ticker, taken, quantity, primary skip code, decisions, reviews), in
    the order saved"""
    rows = conn.execute(
        "SELECT st.strategy, s.side, t.ticker, s.taken, s.quantity, r.code, "
        "(SELECT COUNT(d.risk_decision_id) FROM risk_decisions d WHERE d.signal_id = s.signal_id) AS decisions, "
        "(SELECT COUNT(o.signal_id) FROM order_reviews o WHERE o.signal_id = s.signal_id) AS reviews "
        "FROM signals s JOIN strategies st ON st.strategy_id = s.strategy_id "
        "JOIN tickers t ON t.ticker_id = s.ticker_id "
        "LEFT JOIN skip_reasons r ON r.skip_reason_id = s.primary_skip_reason_id ORDER BY s.signal_id").fetchall()
    return [tuple(row) for row in rows]

def buy_rows(conn) -> list:
    """(signal quantity, account_exposure its risk decision saw, order carries the signal_id, requested shares) per
    buy signal, in the order saved"""
    rows = conn.execute(
        "SELECT s.signal_id, s.quantity, d.account_exposure, o.signal_id AS order_signal, o.requested_quantity "
        "FROM signals s JOIN risk_decisions d ON d.signal_id = s.signal_id "
        "LEFT JOIN orders o ON o.signal_id = s.signal_id AND o.side = 'buy' "
        "WHERE s.side = 'buy' ORDER BY s.signal_id").fetchall()
    return [(row.quantity, float(row.account_exposure), row.order_signal == row.signal_id, row.requested_quantity)
            for row in rows]

def held_by_seller(conn, mode="live") -> dict:
    """A "seller" (live unless told) holding 10 AAPL from a bracket buy this morning; returns bracket_position's
    sample"""
    strategy_id = add_strategy(conn, name="seller", mode=mode)
    return bracket_position(conn, strategy_id, shares=10, opened_at=datetime(2026, 11, 25, 15, 0))

def sell_order(conn) -> tuple:
    """(sell order carries the sell signal's id, exit_reason, requested shares) of the one signal sell sent"""
    row = conn.execute("SELECT s.signal_id, o.signal_id AS order_signal, o.exit_reason, o.requested_quantity "
                       "FROM signals s JOIN orders o ON o.signal_id = s.signal_id "
                       "WHERE s.side = 'sell' AND o.side = 'sell'").fetchone()
    return row.order_signal == row.signal_id, row.exit_reason, row.requested_quantity

def two_positions(conn) -> list:
    """A live "seller" holding two bracket positions of 10 AAPL each, opened this morning; their broker orders"""
    strategy_id = add_strategy(conn, name="seller", mode="live")
    orders = []
    for number in (1, 2):
        sample = bracket_position(conn, strategy_id, shares=10, number=number,
                                  opened_at=datetime(2026, 11, 25, 15, number))
        orders.extend(sample["orders"])
    return orders

SIGNALS_DENIED = pyodbc.ProgrammingError("42000", "The INSERT permission was denied on the object 'signals'")
"""A failed signal save that isn't a lost connection"""

def sell_rows(conn) -> list:
    """(signal_id, exit_reason, requested shares) of every sell order that isn't a bracket leg"""
    rows = conn.execute("SELECT signal_id, exit_reason, requested_quantity FROM orders "
                        "WHERE side = 'sell' AND parent_order_id IS NULL ORDER BY order_id").fetchall()
    return [tuple(row) for row in rows]

class Flaky(Swinger):
    """Test-only strategy: Swinger (whose review raises) that signals nothing while quiet is set"""

    def __init__(self):
        self.quiet = False

    def generate_signal(self, ticker, candles, position):
        return None if self.quiet else super().generate_signal(ticker, candles, position)

class BadPriceSeller(Seller):
    """Test-only strategy: sells every ticker with a NaN entry price (as from a bad last candle)"""

    def generate_signal(self, ticker, candles, position):
        return self.make_signal(ticker=ticker, side="sell", reason="test", entry_price=float("nan"), features={})

ANSWER_DENIED = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'orders'")
"""Saving Alpaca's answer fails after the order was sent"""

ANSWER_SQL = "UPDATE orders SET alpaca_order_id = ?, [status]"
"""save_broker_answer's statement (a leg's cancel answer is saved by another one)"""

def at(time) -> datetime:
    """The cycle time at a New York time on Nov 25"""
    return ny(f"2026-11-25 {time}").to_pydatetime()

class OneShareRead(TradingBroker):
    """TradingBroker that gives its share counts once (to the risk snapshot), then can't be asked for them"""

    def get_positions(self):
        if ("positions",) in self.calls:
            raise BrokerUnavailable("No answer from Alpaca: read timed out")
        return super().get_positions()

def skip_codes(conn) -> set:
    """The skip codes of the last saved signal"""
    rows = conn.execute("SELECT r.code FROM signal_skip_reasons s JOIN skip_reasons r ON r.skip_reason_id = "
                        "s.skip_reason_id WHERE s.signal_id = (SELECT MAX(signal_id) FROM signals)").fetchall()
    return {row.code for row in rows}

class OtherSeller(Seller):
    """Test-only strategy: Seller under the name "other" (reviewed before "seller")"""
    NAME = "other"

LOST = pyodbc.OperationalError("08S01", "Communication link failure")

class LostOnSecond(CycleConnection):
    """CycleConnection that loses the connection the second time a statement starting with sql runs"""

    def __init__(self, conn, sql):
        super().__init__(conn, sql, LOST)
        self.seen = 0

    def _check(self, sql):
        if sql.lstrip().startswith(self.sql):
            self.seen += 1
            if self.seen == 2:
                raise self.error

class SoldByHand(TradingBroker):
    """TradingBroker whose AAPL count drops to 4 once it has been read (a sale by hand after the snapshot)"""

    def get_positions(self):
        counts = super().get_positions()
        self.positions["AAPL"] = 4
        return counts

def two_holders(conn) -> tuple:
    """"other" holding 10 AAPL from yesterday and "seller" holding 10 AAPL from today (both live); returns
    (every broker order, seller's broker orders)"""
    other_id = add_strategy(conn, name="other", mode="live")
    leftover = bracket_position(conn, other_id, shares=10, number=1, opened_at=datetime(2026, 11, 24, 15, 0))
    seller_id = add_strategy(conn, name="seller", mode="live")
    today = bracket_position(conn, seller_id, shares=10, number=2, opened_at=datetime(2026, 11, 25, 15, 0))
    return leftover["orders"] + today["orders"], today["orders"]

def cancelled(broker) -> set:
    """Alpaca IDs of every order the broker was asked to cancel"""
    return {call[1] for call in broker.calls if call[0] == "cancel"}

class CloseFails(CycleConnection):
    """CycleConnection whose close raises, as one already gone does"""

    def close(self):
        raise LOST
