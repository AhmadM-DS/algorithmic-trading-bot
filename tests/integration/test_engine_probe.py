"""
test_engine_probe.py
Integration tests for the orders probe (ORD-PROBE): while "orders" saves are failing, the cycle's last step inserts
one order row on its own connection and always rolls it back; when it inserts, "orders" no longer blocks buys from
the next cycle. A save after the send ("order_answers") is never cleared by it
"""

#Standard Library
import logging
from datetime import timedelta

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from credentials import MissingSecret
from cycle_samples import (NOW, PROBE_DENIED, Alpha, CycleConnection, Opener, held_by_seller, inputs, priced,
                           saved_signals, seen_before)
from engine import run_cycle
from engine.orders import probe_orders
from engine_samples import Buyer, FakeDataClient, Seller, TradingBroker
from fill_samples import FailingCursor, ticker_id
from logger import ChangeLog, db_log
from risk_samples import add_strategy

ANSWER_DENIED = pyodbc.ProgrammingError("42000", "The UPDATE permission was denied on the object 'orders'")

class ProbeConnection:
    """Wraps a real bot_role connection: commits are counted and never made; rollbacks, closes and the timeout are
    recorded and made (a close after a REVERT, as pyodbc's pool can't reuse a connection closed while impersonating);
    a statement starting with sql raises error"""

    def __init__(self, conn, sql="never runs", error=None):
        self._conn = conn
        self.sql, self.error = sql, error
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0
        self.timeouts = []

    def _check(self, sql):
        if sql.lstrip().startswith(self.sql):
            raise self.error

    def execute(self, sql, *params):
        self._check(sql)
        return self._conn.execute(sql, *params)

    def cursor(self):
        return FailingCursor(self._conn.cursor(), self)

    @property
    def timeout(self):
        return self._conn.timeout

    @timeout.setter
    def timeout(self, seconds):
        self.timeouts.append(seconds)
        self._conn.timeout = seconds

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1
        self._conn.rollback()

    def close(self):
        self.closed += 1
        self._conn.execute("REVERT;")
        self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)

class DeadOnClose(ProbeConnection):
    """A ProbeConnection whose close raises the error a dropped connection gives, after closing"""

    def close(self):
        super().close()
        raise pyodbc.OperationalError("08S01", "Communication link failure")

class AutocommitOn(ProbeConnection):
    """A ProbeConnection that says autocommit is on, without turning it on, so nothing can be committed"""
    autocommit = True

class AutocommitUnreadable(ProbeConnection):
    """A ProbeConnection whose autocommit can't be read, as on a half-dead connection"""

    @property
    def autocommit(self):
        raise pyodbc.OperationalError("08S01", "Communication link failure")

class CycleConnectionFake:
    """Stands in for the cycle's own connection: records any rollback or close"""

    def __init__(self):
        self.calls = []

    def rollback(self):
        self.calls.append("rollback")

    def close(self):
        self.calls.append("close")

def probe(connect, failed_writes, watch=None, cycle_conn=None, seconds=5):
    """Run probe_orders at NOW with a fresh watch unless one is given"""
    probe_orders(connect, failed_writes, NOW, watch or ChangeLog(db_log), cycle_conn=cycle_conn, seconds=seconds)

def ready(conn):
    """Give the probe's connection a strategy and a ticker to borrow; return it"""
    add_strategy(conn)
    ticker_id(conn)
    return conn

def probe_rows(conn) -> int:
    """Count the probe order rows conn can see"""
    conn.execute("SET LOCK_TIMEOUT 5000;")
    return conn.execute("SELECT COUNT(order_id) FROM orders WHERE client_order_id LIKE 'probe-%'").fetchone()[0]

def probe_lines(caplog) -> list:
    """(level, message) of every db line at INFO or above that mentions the probe"""
    return [(record.levelname, record.getMessage()) for record in caplog.records
            if record.levelno >= logging.INFO and "probe" in record.getMessage().lower()]

def test_probe_that_inserts_clears_orders_and_keeps_no_row(bot_connect, admin_conn):
    """Clear only "orders" when the probe row inserts, never commit it, roll it back and close the connection, so no
    row is left"""
    conn = ready(ProbeConnection(bot_connect()))
    failed_writes = {"orders", "signals"}

    probe(lambda: conn, failed_writes)

    assert (failed_writes, conn.commits, conn.rollbacks, conn.closed, probe_rows(admin_conn)) == \
        ({"signals"}, 0, 1, 1, 0)

def test_probe_queries_wait_at_most_the_given_seconds(bot_connect):
    """Set the probe connection's query timeout before it runs anything, so a lock can't hold up the exits"""
    conn = ready(ProbeConnection(bot_connect()))

    probe(lambda: conn, {"orders"}, seconds=7)

    assert conn.timeouts == [7]

def test_probe_on_an_autocommit_connection_inserts_nothing_and_keeps_orders_failing(bot_connect, caplog):
    """Keep "orders" failing and insert nothing when autocommit is on, since the insert would commit a row the probe
    can't roll back; the connection is still closed"""
    conn = ready(AutocommitOn(bot_connect()))
    failed_writes = {"orders"}

    probe(lambda: conn, failed_writes)

    assert (failed_writes, conn.timeouts, conn.closed) == ({"orders"}, [], 1)
    assert [level for level, message in probe_lines(caplog) if "autocommit" in message] == ["WARNING"]

def test_probe_whose_autocommit_cannot_be_read_keeps_orders_failing_and_closes(bot_connect):
    """Keep "orders" failing, raise nothing and still close the connection when even its autocommit can't be read"""
    conn = ready(AutocommitUnreadable(bot_connect()))
    failed_writes = {"orders"}

    probe(lambda: conn, failed_writes)

    assert (failed_writes, conn.closed) == ({"orders"}, 1)

@pytest.mark.parametrize("sql, error", [
    ("INSERT INTO orders", pyodbc.OperationalError("HYT00", "Query timeout expired")),
    ("INSERT INTO orders", pyodbc.OperationalError("08S01", "Communication link failure")),
    ("SELECT MIN(strategy_id)", pyodbc.ProgrammingError("42000", "The SELECT permission was denied"))])
def test_probe_that_times_out_loses_its_connection_or_cannot_borrow_keeps_orders_failing(bot_connect, sql, error):
    """Keep "orders" failing, raising nothing, rolling back and closing once, when the insert times out, the
    connection drops mid-insert, or the borrow read fails"""
    conn = ready(ProbeConnection(bot_connect(), sql, error))
    failed_writes = {"orders"}

    probe(lambda: conn, failed_writes)

    assert (failed_writes, conn.rollbacks, conn.closed) == ({"orders"}, 1, 1)

def test_probe_never_clears_order_answers(bot_connect):
    """Clear only "orders" and leave "order_answers" (a save after the send) failing, even when the probe row
    inserts"""
    conn = ready(ProbeConnection(bot_connect()))
    failed_writes = {"orders", "order_answers"}

    probe(lambda: conn, failed_writes)

    assert failed_writes == {"order_answers"}

def test_probe_whose_connection_fails_to_close_still_clears_orders(bot_connect, caplog):
    """Clear "orders", raise nothing and log the close failure when the row inserted but the connection then failed
    to close"""
    conn = ready(DeadOnClose(bot_connect()))
    failed_writes = {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(lambda: conn, failed_writes)

    closes = [message for _, message in probe_lines(caplog) if message.startswith("Couldn't close")]
    assert (failed_writes, conn.commits, len(closes)) == (set(), 0, 1)

def test_probe_whose_insert_is_denied_keeps_orders_failing(bot_connect):
    """Keep "orders" failing when the probe row can't be inserted, and still roll back and close uncommitted"""
    conn = ready(ProbeConnection(bot_connect(), "INSERT INTO orders", PROBE_DENIED))
    failed_writes = {"orders"}

    probe(lambda: conn, failed_writes)

    assert (failed_writes, conn.commits, conn.rollbacks, conn.closed) == ({"orders"}, 0, 1, 1)

def test_probe_with_no_ticker_to_borrow_keeps_orders_failing_and_says_so(bot_connect, caplog):
    """Keep "orders" failing, raising nothing, and say why when there's no tickers row for the probe to borrow"""
    conn = ProbeConnection(bot_connect())
    failed_writes = {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(lambda: conn, failed_writes)

    [(level, message)] = probe_lines(caplog)
    assert (failed_writes, conn.closed, level, "borrow" in message) == ({"orders"}, 1, "WARNING", True)

def test_probe_that_cannot_connect_keeps_orders_failing(caplog):
    """Keep "orders" failing, raising nothing, and log one warning when the probe's connection can't be opened"""
    def unreachable():
        raise pyodbc.OperationalError("08001", "TCP Provider: No connection could be made")
    failed_writes = {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(unreachable, failed_writes)

    assert (failed_writes, [level for level, _ in probe_lines(caplog)]) == ({"orders"}, ["WARNING"])

def test_probe_whose_password_is_missing_keeps_orders_failing_and_names_the_error(caplog):
    """Keep "orders" failing, raising nothing, when the connection can't be built (a secret missing), and log the
    error's type"""
    def no_password():
        raise MissingSecret("DB_PASSWORD isn't in the secret store")
    failed_writes = {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(no_password, failed_writes)

    [(level, message)] = probe_lines(caplog)
    assert (failed_writes, level, "MissingSecret" in message) == ({"orders"}, "WARNING", True)

def test_probe_never_uses_the_cycles_own_connection(caplog):
    """Keep "orders" failing, and never roll back or close it, when connect hands back the cycle's own connection"""
    cycle_conn, failed_writes = CycleConnectionFake(), {"orders"}
    caplog.set_level(logging.INFO, logger="db")

    probe(lambda: cycle_conn, failed_writes, cycle_conn=cycle_conn)

    [(level, _)] = probe_lines(caplog)
    assert (failed_writes, cycle_conn.calls, level) == ({"orders"}, [], "WARNING")

def test_probe_never_connects_while_orders_saves_work():
    """Open no connection when "orders" isn't failing, even while other saves are ("order_answers" included)"""
    opened = []
    failed_writes = {"signals", "order_answers"}

    probe(lambda: opened.append(1), failed_writes)

    assert (opened, failed_writes) == ([], {"signals", "order_answers"})

def test_probe_logs_once_when_it_starts_failing_and_once_when_it_works(bot_connect, caplog):
    """Log a warning on the first failed probe, nothing on the second, and one line when a probe inserts"""
    watch, failed_writes = ChangeLog(db_log), {"orders"}
    caplog.set_level(logging.INFO, logger="db")
    for _ in range(2):
        probe(lambda: ProbeConnection(bot_connect(), "INSERT INTO orders", PROBE_DENIED), failed_writes, watch)
    working = ready(ProbeConnection(bot_connect()))

    probe(lambda: working, failed_writes, watch)

    assert ([level for level, _ in probe_lines(caplog)], failed_writes) == (["WARNING", "INFO"], set())

def test_probe_failure_is_logged_again_after_an_order_cleared_orders(bot_connect, caplog):
    """Forget a failing probe, without a line and without connecting, once an order row saved and cleared "orders",
    so the next outage's first failed probe is logged"""
    watch, failed_writes = ChangeLog(db_log), {"orders"}
    caplog.set_level(logging.INFO, logger="db")
    probe(lambda: ProbeConnection(bot_connect(), "INSERT INTO orders", PROBE_DENIED), failed_writes, watch)
    failed_writes.discard("orders")
    opened = []
    probe(lambda: opened.append(1), failed_writes, watch)
    failed_writes.add("orders")

    probe(lambda: ProbeConnection(bot_connect(), "INSERT INTO orders", PROBE_DENIED), failed_writes, watch)

    assert (opened, [level for level, _ in probe_lines(caplog)]) == ([], ["WARNING", "WARNING"])

def test_cycle_probe_runs_last_so_its_clear_counts_from_the_next_cycle(bot_conn):
    """Probe once at the end of the cycle: that cycle's buy stays blocked and "orders" is cleared, so the next
    cycle's buy is sent; the probe row is rolled back and never committed"""
    for name in ("buyer", "alpha"):
        add_strategy(bot_conn, name=name, mode="live")
    ticker_id(bot_conn)
    broker, state, opener = TradingBroker(), seen_before(), Opener(CycleConnection(bot_conn))
    state.failed_writes.add("orders")
    run_cycle(inputs(None, {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker, connect=opener), state)
    first = (broker.buys(), saved_signals(bot_conn)[-1][5], set(state.failed_writes))
    later = NOW + timedelta(seconds=90)
    fresh = FakeDataClient("MSFT", prices={"MSFT": 3.0}, traded_at=later - timedelta(seconds=5))

    run_cycle(inputs(CycleConnection(bot_conn), {"alpha": Alpha()}, now=later, watchlist=("MSFT",),
                     data_client=fresh, broker=broker), state)

    assert (first, [buy[0] for buy in broker.buys()], probe_rows(bot_conn),
            [probe.commits for probe in opener.probes]) == (([], "database_write_failed", set()), ["MSFT"], 0, [0])

def test_cycle_probe_leaves_an_orders_failure_from_its_own_cycle_for_the_next(bot_conn):
    """Don't probe an "orders" failure that began in this cycle, so it's still failing when DB-20 checks after the
    cycle and is alerted; the next cycle's probe clears it"""
    add_strategy(bot_conn, name="buyer", mode="live")
    state = seen_before()
    first = Opener(CycleConnection(bot_conn, "INSERT INTO orders", PROBE_DENIED), probe_conn=bot_conn)
    run_cycle(inputs(None, {"buyer": Buyer()}, data_client=priced("AAPL"), broker=TradingBroker(), connect=first),
              state)
    after_first = (len(first.probes), set(state.failed_writes))
    second = Opener(CycleConnection(bot_conn))

    run_cycle(inputs(None, {}, now=NOW + timedelta(seconds=60), connect=second), state)

    assert (after_first, len(second.probes), state.failed_writes) == ((0, {"orders"}), 1, set())

def test_cycle_probe_skips_an_outage_that_failed_again_in_its_cycle(bot_conn):
    """Don't probe when "orders" was failing as the cycle began and a sell's order row failed again during it, so
    a working probe can't hide that new failure behind a "works again" alert"""
    sample = held_by_seller(bot_conn)
    broker, state = TradingBroker(sample["orders"], positions={"AAPL": 10}), seen_before()
    state.failed_writes.add("orders")
    opener = Opener(CycleConnection(bot_conn, "INSERT INTO orders", PROBE_DENIED), probe_conn=bot_conn)

    run_cycle(inputs(None, {"seller": Seller()}, data_client=priced("AAPL"), broker=broker, connect=opener), state)

    assert (broker.sells(), len(opener.probes), state.failed_writes) == ([], 0, {"orders"})

@pytest.mark.parametrize("failing", [set(), {"order_answers"}])
def test_cycle_opens_no_probe_while_orders_saves_work(bot_conn, failing):
    """Open no probe connection in a cycle where "orders" isn't failing, even while "order_answers" is"""
    state, opener = seen_before(), Opener(CycleConnection(bot_conn))
    state.failed_writes.update(failing)

    run_cycle(inputs(None, {}, connect=opener), state)

    assert (opener.probes, state.failed_writes) == ([], failing)

def test_cycle_probe_runs_even_when_the_strategies_step_fails(bot_conn, monkeypatch):
    """Still probe at the end of a cycle whose strategies step hit a bug"""
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("engine.cycle.run_strategies", broken)
    ticker_id(bot_conn)
    state, opener = seen_before(), Opener(CycleConnection(bot_conn))
    state.failed_writes.add("orders")

    run_cycle(inputs(None, {"buyer": Buyer()}, connect=opener), state)

    assert (len(opener.probes), state.failed_writes) == (1, set())

def test_cycle_probe_that_fails_keeps_orders_failing_for_the_next_cycle(bot_conn):
    """Probe once at the end of the cycle, and when it can't insert keep "orders" failing, so buys stay blocked"""
    add_strategy(bot_conn, name="buyer", mode="live")
    broker, state = TradingBroker(), seen_before()
    opener = Opener(CycleConnection(bot_conn), PROBE_DENIED)
    state.failed_writes.add("orders")

    run_cycle(inputs(None, {"buyer": Buyer()}, data_client=priced("AAPL"), broker=broker, connect=opener), state)

    assert (len(opener.probes), broker.buys(), saved_signals(bot_conn)[-1][5], state.failed_writes) == \
        (1, [], "database_write_failed", {"orders"})

def test_cycle_probe_keeps_buys_blocked_while_a_sent_buys_answer_is_still_unsaved(bot_conn):
    """Keep buys blocked when an AAPL buy reached Alpaca but its answer couldn't be saved ("order_answers", which
    the probe never clears): a second strategy's MSFT buy isn't sent"""
    for name in ("buyer", "alpha"):
        add_strategy(bot_conn, name=name, mode="live")
    broker, state = TradingBroker(), seen_before()
    run_cycle(inputs(CycleConnection(bot_conn, "UPDATE orders", ANSWER_DENIED), {"buyer": Buyer()},
                     data_client=priced("AAPL"), broker=broker), state)
    later = NOW + timedelta(seconds=90)
    fresh = FakeDataClient("MSFT", prices={"MSFT": 3.0}, traded_at=later - timedelta(seconds=5))

    run_cycle(inputs(CycleConnection(bot_conn, "UPDATE orders", ANSWER_DENIED), {"alpha": Alpha()}, now=later,
                     watchlist=("MSFT",), data_client=fresh, broker=broker), state)

    msft_buy = [row[5] for row in saved_signals(bot_conn) if row[:3] == ("alpha", "buy", "MSFT")]
    assert ([buy[0] for buy in broker.buys()], msft_buy, state.failed_writes) == \
        (["AAPL"], ["database_write_failed"], {"order_answers"})
