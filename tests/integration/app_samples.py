"""
app_samples.py
Shared fakes for the app tests: a broker, a calendar source, a cycle recorder and the services they make up
"""

#Standard Library
from datetime import date

#Local Imports
from app.settings_check import check_app_settings, configured
from app.state import BotState, Services
from cycle_samples import CycleConnection, Notes
from engine_samples import CALENDAR, Buyer, ny
from labels import LabelRun
from monitoring import HealthReading
from watchlist import Screened

WEDNESDAY = date(2026, 11, 25)

def at(text: str):
    """A New York wall-clock time on Wednesday Nov 25 2026 (a full trading day), as a UTC datetime"""
    return ny(f"2026-11-25 {text}").to_pydatetime()

class AppBroker:
    """Stands in for AlpacaBroker in the app's jobs: a tradable list, counted, or an error"""

    def __init__(self, tradable=("AAPL", "MSFT"), error=None):
        self.tradable, self.error = set(tradable), error
        self.tradable_calls = 0

    def get_tradable_tickers(self):
        self.tradable_calls += 1
        if self.error is not None:
            raise self.error
        return set(self.tradable)

class CalendarSource:
    """Stands in for data.get_calendar: returns calendar (CALENDAR by default), records each (start, end), raises
    the queued errors"""

    def __init__(self, errors=(), calendar=None):
        self.errors = list(errors)
        self.calendar = CALENDAR if calendar is None else calendar
        self.calls = []

    def __call__(self, trading_client, start, end):
        self.calls.append((start, end))
        if self.errors:
            raise self.errors.pop(0)
        return dict(self.calendar)

class CycleRecorder:
    """Stands in for run_cycle: keeps each tick's inputs and returns report (None by default), or each in failed_writes
    order: a set of names to put in the cycle state's failed_writes on that cycle"""

    def __init__(self, report=None, failed_writes=()):
        self.inputs = []
        self.report = report
        self.failed_writes = list(failed_writes)

    def __call__(self, inputs, state):
        self.inputs.append(inputs)
        if self.failed_writes:
            state.failed_writes.new_cycle()
            state.failed_writes.clear()
            state.failed_writes.update(self.failed_writes.pop(0))
        return self.report

class HealthReaderFake:
    """Stands in for monitoring's HealthReader: returns reading (every value filled by default) with the queued
    database sizes (used_mb, max_mb) in turn, and keeps the clients of each read"""

    def __init__(self, sizes=(), process="bot"):
        self.sizes = list(sizes)
        self.process = process
        self.clients = []

    def read(self, conn, clients):
        self.clients.append(list(clients))
        used_mb, max_mb = self.sizes.pop(0) if self.sizes else (120, 2048)
        return HealthReading(process=self.process, cpu_pct=12.5, memory_pct=40.0, disk_pct=70.0, api_calls=31,
                             rate_limit_remaining=168, db_used_mb=used_mb, db_max_mb=max_mb)

AUDIT_PARAMETERS = ("conn", "broker", "now", "calendar", "watch")
REMINDER_PARAMETERS = ("conn", "now", "calendar", "watch")
LABEL_PARAMETERS = ("conn", "data_client", "calendar", "now")

class Recorder:
    """Stands in for a job's function (the audit catch-up, the reminders): keeps each call's arguments by name, adds
    its name to a shared order list when given one, and returns the queued results (an empty list after them)"""

    def __init__(self, name: str, parameters: tuple, order: list | None = None, results=(), empty=list):
        self.name, self.parameters, self.order, self.empty = name, parameters, order, empty
        self.results = list(results)
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append({**dict(zip(self.parameters, args)), **kwargs})
        if self.order is not None:
            self.order.append(self.name)
        return self.results.pop(0) if self.results else self.empty()

def audit_recorder(order: list | None = None, results=()) -> Recorder:
    """A Recorder standing in for audit.catch_up_audits"""
    return Recorder("audit", AUDIT_PARAMETERS, order, results)

def label_recorder(order: list | None = None, results=()) -> Recorder:
    """A Recorder standing in for labels.label_shadow_buys: returns the queued LabelRuns, then empty ones"""
    return Recorder("labels", LABEL_PARAMETERS, order, results, empty=LabelRun)

def reminder_recorder(order: list | None = None) -> Recorder:
    """A Recorder standing in for audit.audit_reminders"""
    return Recorder("reminders", REMINDER_PARAMETERS, order)

class Connector:
    """Hands out the test connection (closes recorded, never made); raises the queued errors first"""

    def __init__(self, conn, errors=()):
        self.conn = CycleConnection(conn)
        self.errors = list(errors)

    def __call__(self):
        if self.errors:
            raise self.errors.pop(0)
        return self.conn

def screened(screen):
    """Wrap a fake screen so a plain list of hits it returns comes back as a Screened, as watchlist.screen's does"""
    def run():
        result = screen()
        return result if isinstance(result, Screened) else Screened(tuple(result))
    return run

def services(conn, *, notes=None, broker=None, calendar=None, cycle=None, screen=None, strategies=None,
             connect=None, settle=None, catch_up=None, reports=None, retries=None, audit=None,
             reminders=None, unsettled=None, label=None) -> Services:
    """Services wired to the test database and fakes"""
    return Services(trading_client=object(), data_client=object(), broker=broker or AppBroker(),
                    strategies=[Buyer()] if strategies is None else strategies, git_commit="c" * 40,
                    trading_mode="PAPER", screen=screened(screen or (lambda: ["AAPL", "MSFT"])),
                    connect=connect or Connector(conn), notify=(notes or Notes()).send,
                    settle=settle or (lambda conn, broker, now: []),
                    catch_up=catch_up or (lambda conn, broker, now: None),
                    get_calendar=calendar or CalendarSource(), cycle=cycle or CycleRecorder(),
                    retry=(lambda: retries.append(1) or 0) if retries is not None else (lambda: 0),
                    report_failed=(lambda: reports.append(1) or 0) if reports is not None else
                    (lambda: 0), audit=audit or audit_recorder(), reminders=reminders or reminder_recorder(),
                    unsettled=unsettled or (lambda conn, now, **kwargs: []), label=label or label_recorder())

def bot_state(health_reader=None, **changes) -> BotState:
    """A fresh BotState with constants.py's settings, some changed, and a fake health reader"""
    settings, _ = check_app_settings({**configured(), **changes})
    return BotState(settings=settings, health_reader=health_reader or HealthReaderFake())

def events(conn, event_type: str) -> list:
    """The details of every bot_events row of one type, oldest first"""
    rows = conn.execute("SELECT details FROM bot_events WHERE event_type = ? ORDER BY bot_event_id",
                        (event_type,)).fetchall()
    return [row.details for row in rows]

def lifecycle(conn, event_type: str) -> list:
    """(process, git_commit, details) of every bot_events row of one type, oldest first"""
    rows = conn.execute("SELECT process, git_commit, details FROM bot_events WHERE event_type = ? "
                        "ORDER BY bot_event_id", (event_type,)).fetchall()
    return [(row.process, row.git_commit, row.details) for row in rows]

def criticals(notes: Notes) -> list:
    """Every critical message sent"""
    return [message for kind, message in notes.sent if kind == "critical"]

def warnings(notes: Notes) -> list:
    """Every health message sent"""
    return [message for kind, message in notes.sent if kind == "health"]

def routines(notes: Notes) -> list:
    """Every routine message sent"""
    return [message for kind, message in notes.sent if kind == "routine"]
