"""
digest_samples.py
Shared rows for the digest and summary tests: positions with their fills, signals in a window, and a connection
that fails one chosen bot_events save and records the order of saves, commits and sends
"""

#Standard Library
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import count

#Third Party Libraries
import pyodbc

#Local Imports
from app_samples import Connector
from cycle_samples import CycleConnection, Notes
from risk_samples import add_strategy, ticker_id
from storage.fills import close_position, insert_position, insert_trade
from storage.orders import insert_order
from storage.signals import insert_signal

TEN = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
"""10:00 New York on Wednesday Nov 25 2026"""
ELEVEN = TEN + timedelta(hours=1)
_numbers = count(1)

def add_fill(conn, strategy_id: int, side: str, filled_at: datetime, *, position_id: int | None = None,
             holding_type: str = "day", ticker: str = "AAPL") -> int:
    """Save one fill (and its order); a buy opens a position unless position_id is given. Returns the position_id"""
    number = next(_numbers)
    ticker_key = ticker_id(conn, ticker)
    if position_id is None:
        position_id = insert_position(conn, strategy_id=strategy_id, ticker_id=ticker_key, signal_id=None,
                                      time_frame="15Min", holding_type=holding_type, opened_at=filled_at,
                                      quantity=5, price=Decimal("100"))
    order_id = insert_order(conn, client_order_id=f"digest-{number}", side=side, quantity=5, order_type="market",
                            time_in_force="day", submitted_at=filled_at, status="filled", strategy_id=strategy_id,
                            ticker_id=ticker_key, position_id=position_id, alpaca_order_id=f"alpaca-digest-{number}",
                            exit_reason=None if side == "buy" else "signal")
    insert_trade(conn, fill_id=f"fill-digest-{number}", side=side, quantity=5, filled_at=filled_at,
                 fill_price=Decimal("100"), time_frame="15Min", exit_reason=None if side == "buy" else "signal",
                 position_id=position_id, order_id=order_id)
    return position_id

def close(conn, position_id: int, closed_at: datetime, realized_pnl: str):
    """Close a position the way the fill handler does"""
    close_position(conn, position_id, closed_at, "signal", Decimal(realized_pnl))

def add_skipped_signal(conn, strategy_id: int, skip_reason: str, generated_at: datetime, *, side: str = "buy",
                       holding_type: str = "day") -> int:
    """Save a signal that wasn't taken, with skip_reason as its first reason"""
    return insert_signal(
        conn, side=side, time_frame="15Min", holding_type=holding_type, ticker="AAPL", strategy_id=strategy_id,
        quantity=0, stop_price=None, target_price=None, reason="test", strategy_version="1.0.0",
        generated_at=generated_at, source="live", git_commit="a" * 40, market_data_plan="delayed", data_feed="sip",
        skip_reasons=(skip_reason,))

def add_event(conn, event_type: str, details: str, occurred_at: datetime, strategy_id: int | None = None):
    """Save a bot_events row at a chosen time (the column's default is the database's clock)"""
    conn.execute("INSERT INTO bot_events (event_type, details, strategy_id, occurred_at) VALUES (?, ?, ?, ?)",
                 (event_type, details, strategy_id, occurred_at.replace(tzinfo=None)))

def add_heartbeat(conn, recorded_at: datetime, *, api_calls: int, rate_limit_remaining: int | None,
                  process: str = "bot"):
    """Save one heartbeat with the rate-limit readings that matter here"""
    conn.execute("INSERT INTO health_status (process, recorded_at, api_calls, rate_limit_remaining, errors) "
                 "VALUES (?, ?, ?, ?, 0)", (process, recorded_at.replace(tzinfo=None), api_calls,
                                            rate_limit_remaining))

def add_data_check(conn, checked_at: datetime, status: str, ticker: str = "AAPL"):
    """Save one data_health row with a status"""
    conn.execute("INSERT INTO data_health (checked_at, time_frame, missing_candles, zero_volume, duplicates, "
                 "empty_values, market_data_plan, [status], ticker_id) "
                 "VALUES (?, '15Min', 0, 0, 0, 0, 'delayed', ?, ?)",
                 (checked_at.replace(tzinfo=None), status, ticker_id(conn, ticker)))

def label_shadow_buy(conn, signal_id: int, *, pnl: str | None = None, exit_reason: str | None = None,
                     status: str | None = None):
    """Give a shadow buy a simulated label with how it ended, or a label_status"""
    conn.execute("UPDATE signals SET label_pnl = ?, label_exit = ?, label_status = ?, "
                 "label_source = CASE WHEN ? IS NULL THEN NULL ELSE 'simulated' END WHERE signal_id = ?",
                 (None if pnl is None else Decimal(pnl), exit_reason, status, pnl, signal_id))


def _flat(params) -> list:
    """The statement's parameters, given one by one or as one tuple"""
    return list(params[0]) if len(params) == 1 and isinstance(params[0], (list, tuple)) else list(params)

class Recorded(CycleConnection):
    """The test connection, recording ("save", details) for each bot_events insert and ("commit",) for each commit
    into log; the save whose details start with fail_on raises"""

    def __init__(self, conn, log: list, fail_on: str | None = None):
        super().__init__(conn)
        self.log, self.fail_on = log, fail_on

    def commit(self):
        super().commit()
        self.log.append(("commit",))

    def saved(self, sql, params):
        if not sql.lstrip().startswith("INSERT INTO bot_events"):
            return
        details = next((value for value in _flat(params) if isinstance(value, str) and " " in value), "")
        if self.fail_on is not None and details.startswith(self.fail_on):
            raise pyodbc.OperationalError("down")
        self.log.append(("save", details))

    def cursor(self):
        return _RecordedCursor(self._conn.cursor(), self)

class _RecordedCursor:
    """A cursor that tells its Recorded connection about each statement first"""

    def __init__(self, cursor, owner):
        self._cursor, self._owner = cursor, owner

    def execute(self, sql, *params):
        self._owner.saved(sql, params)
        return self._cursor.execute(sql, *params)

    def __getattr__(self, name):
        return getattr(self._cursor, name)

class RecordedNotes(Notes):
    """Notes that also add ("send", kind) to the shared log"""

    def __init__(self, log: list):
        super().__init__()
        self.log = log

    def send(self, kind, message, asset=None):
        self.log.append(("send", kind))
        return super().send(kind, message, asset)

def recorded(conn, log: list, fail_on: str | None = None) -> Connector:
    """A Connector handing out a Recorded connection"""
    connector = Connector(conn)
    connector.conn = Recorded(conn, log, fail_on)
    return connector

def committed_before_sent(log: list, kind: str, detail_start: str) -> bool:
    """True when the row starting with detail_start was saved, then a commit, then the first kind message sent"""
    save = next(i for i, entry in enumerate(log) if entry[0] == "save" and entry[1].startswith(detail_start))
    send = log.index(("send", kind))
    return save < send and ("commit",) in log[save:send]

class Spied(CycleConnection):
    """The test connection, keeping every string parameter its statements were given"""

    def __init__(self, conn):
        super().__init__(conn)
        self.params = []

    def execute(self, sql, *params):
        self.params += [value for value in _flat(params) if isinstance(value, str)]
        return super().execute(sql, *params)

    def cursor(self):
        return _SpiedCursor(self._conn.cursor(), self)

class _SpiedCursor:
    """A cursor that hands its statements' string parameters to its Spied connection"""

    def __init__(self, cursor, owner):
        self._cursor, self._owner = cursor, owner

    def execute(self, sql, *params):
        self._owner.params += [value for value in _flat(params) if isinstance(value, str)]
        return self._cursor.execute(sql, *params)

    def __getattr__(self, name):
        return getattr(self._cursor, name)

class SpyConnector:
    """Hands out a new Spied connection on each call and keeps them all in opened"""

    def __init__(self, conn):
        self.conn, self.opened = conn, []

    def __call__(self):
        self.opened.append(Spied(self.conn))
        return self.opened[-1]

    def reading(self, start: str) -> list:
        """The connections given a string parameter starting with start (an event type, or a detail's first word)"""
        return [conn for conn in self.opened if any(value.startswith(start) for value in conn.params)]
