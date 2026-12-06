"""
stream_upkeep.py
The fill stream's minute upkeep after each catch-up: its heartbeat, resending its failed Discord messages, and its own
daily failed-message report (6.5 D2, 6.2a T1)
"""

#Standard Library
from datetime import datetime

#Local Imports
from app.clock import daily_due, ny_date
from app.settings_check import AppSettings
from logger import ChangeLog, health_log
from monitoring import beat

HEARTBEAT = "heartbeat"

class StreamUpkeep:
    """Called once a minute by FillStream.run; never raises, so the catch-up loop always goes on"""

    def __init__(self, *, health_reader, clients, settings: AppSettings, connect, notify, retry, report_failed):
        """Set up the upkeep

        Parameters:
            health_reader (HealthReader): From start_process
            clients (iterable): The fill stream's Alpaca clients, built through alpaca_client
            settings (AppSettings): From start_process (NOTIFY_FAILED_REPORT_TIME, HEALTH_QUERY_SECONDS)
            connect (callable): Opens a database connection
            notify (callable): Sends (kind, message) like notifications.send
            retry (callable): notifications.retry_failed
            report_failed (callable): notifications.report_failed
        """
        self.health_reader = health_reader
        self.clients = tuple(clients)
        self.settings = settings
        self.connect = connect
        self.notify = notify
        self.retry = retry
        self.report_failed = report_failed
        self.watch = ChangeLog(health_log)
        self.reported_day = None

    def __call__(self, now: datetime):
        """Run one minute's upkeep

        Parameters:
            now (datetime): The time now, timezone-aware
        """
        self._heartbeat(now)
        self._guarded("resend", self.retry)
        if daily_due(now, self.settings.failed_report_time, self.reported_day):
            if self._guarded("report", self.report_failed):
                self.reported_day = ny_date(now)

    def _heartbeat(self, now: datetime):
        """Save the fill stream's heartbeat (queries wait at most HEALTH_QUERY_SECONDS); alert once when it can't be
        saved and once when it can again"""
        alert = lambda message: self.notify("critical", message)
        try:
            conn = self.connect()
            try:
                conn.timeout = self.settings.health_query_seconds
                beat(conn, self.health_reader, self.clients, None, now)
                conn.commit()
            finally:
                conn.close()
        except Exception as error:
            self.watch.failed(HEARTBEAT, f"The fill stream couldn't save its heartbeat: {type(error).__name__}: "
                                         f"{error}. Tried again every minute.", alert)
            return
        self.watch.recovered(HEARTBEAT, "The fill stream's heartbeat is saved again.", alert)

    def _guarded(self, what: str, action) -> bool:
        """Run action; log a failure instead of raising (notifications never raise, so this is a backstop)"""
        try:
            action()
        except Exception as error:
            health_log.error(f"Fill stream {what} failed: {type(error).__name__}: {error}", exc_info=error)
            return False
        return True
