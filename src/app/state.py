"""
state.py
What the bot is built with (Services) and what it remembers between ticks (BotState); all of it rebuilt on a restart
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import date, datetime

#Local Imports
from app.settings_check import AppSettings
from audit import AuditWatch, audit_reminders, catch_up_audits
from data import get_calendar
from engine import CycleState, run_cycle
from execution import settle_stuck_orders, unsettled_orders
from fills import catch_up
from labels import label_shadow_buys
from logger import ChangeLog, health_log, signals_log
from monitoring import CycleReport, EmptyReader, HealthReader
from notifications import report_failed, retry_failed, send
from storage.connections import get_connection
from watchlist import Watchlist

@dataclass(frozen=True)
class Services:
    """The clients and functions main.py builds once; tests swap in fakes"""
    trading_client: object
    data_client: object
    broker: object
    strategies: list
    git_commit: str
    trading_mode: str
    screen: object
    connect: object = get_connection
    notify: object = send
    settle: object = settle_stuck_orders
    catch_up: object = catch_up
    get_calendar: object = get_calendar
    cycle: object = run_cycle
    retry: object = retry_failed
    report_failed: object = report_failed
    audit: object = catch_up_audits
    reminders: object = audit_reminders
    unsettled: object = unsettled_orders
    label: object = label_shadow_buys

@dataclass
class BotState:
    """What the bot keeps between ticks (APP-4); safe to lose: a restart rebuilds each part from the database and
    Alpaca

    runnable, calendar and watchlist are None until they first load; screen_runs are the screener runs done on
    watchlist_day (minutes after the open), screen_retry_at when a failed run may screen again (None after one that
    worked), screen_failed whether a screen failed since the last one that worked (across days, so a restore alone
    never reports the watchlist working again), watchlist_sent the list last announced, and max_tickers the most tickers the data API budget allows (None
    until the strategies load, then MAX_TICKERS or less, APP-12); tradable is Alpaca's tradable list from the
    day's sync (the day is done["tradable"]), reused by each screen; done maps a once-a-day job to the New York
    date it last ran; open_day is the New York date the bot last saw the market open; audit_ran_at is when the
    end-of-day audit last ran cleanly (None since startup, so it runs on the first tick with a calendar);
    audit_retry_at is when to try again after a try that didn't finish (None when the last one did); labels_ran_at
    and labels_retry_at are the same for the shadow labeler, and label_watch the causes shadow buys fail to label with.
    health_reader reads the heartbeat's values; cycle_report is the cycle that ran since the last heartbeat (None when
    none did); write_watch the failing saves already alerted (DB-20). digests_sent maps each digest kind to where
    its last window ended (None until read from bot_events, and again after a failed run, 6.5b D2); summaries_sent
    the same for each daily summary's New York date; modes each strategy's last saved mode (MON-13).
    """
    settings: AppSettings
    cycle_state: CycleState = field(default_factory=CycleState)
    runnable: dict | None = None
    calendar: dict | None = None
    calendar_day: date | None = None
    watchlist: Watchlist | None = None
    watchlist_day: date | None = None
    screen_runs: frozenset = frozenset()
    screen_retry_at: datetime | None = None
    screen_failed: bool = False
    watchlist_sent: tuple | None = None
    max_tickers: int | None = None
    tradable: set | None = None
    open_day: date | None = None
    done: dict = field(default_factory=dict)
    watch: ChangeLog = field(default_factory=lambda: ChangeLog(health_log))
    health_reader: HealthReader | EmptyReader | None = None
    cycle_report: CycleReport | None = None
    write_watch: ChangeLog = field(default_factory=lambda: ChangeLog(health_log))
    audit_watch: AuditWatch = field(default_factory=AuditWatch)
    audit_ran_at: datetime | None = None
    audit_retry_at: datetime | None = None
    labels_ran_at: datetime | None = None
    labels_retry_at: datetime | None = None
    label_watch: ChangeLog = field(default_factory=lambda: ChangeLog(signals_log))
    digests_sent: dict | None = None
    summaries_sent: dict | None = None
    modes: dict | None = None
