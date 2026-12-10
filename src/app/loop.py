"""
loop.py
The main loop: one tick per CYCLE_SECONDS boundary, skip a tick a long cycle ran over, and stop cleanly when asked
"""

#Standard Library
from functools import partial
import signal
import sys
import time

#Local Imports
from app.clock import next_tick, utc_now
from config.constants import FORCE_STOP_AFTER_SECONDS, SHUTDOWN_POLL_SECONDS
from logger import ChangeLog, health_log
from notifications import send

STOP_SIGNALS = ("SIGINT", "SIGTERM", "SIGBREAK")

class StopFlag:
    """Set by Ctrl+C or a stop signal, so the current step finishes instead of being cut off mid-way

    Python's default Ctrl+C raises wherever the code is, e.g. between sending an order and saving its row. A second
    request quits at once, for when a step hangs, but only force_after_seconds after the first: a quick double press
    could cut a close between cancelling its stop and target and sending the sell.
    """

    def __init__(self, exit=sys.exit, clock=time.monotonic, force_after_seconds: float = FORCE_STOP_AFTER_SECONDS):
        self.requested = False
        self.reason = None
        self._exit, self._clock, self._force_after = exit, clock, force_after_seconds
        self._first_at = None

    def request(self, reason: str):
        """Ask the loop to stop after the current step; a later request quits at once once force_after_seconds
        have passed since the first (an earlier one is ignored and logged)

        Parameters:
            reason (str): What asked, e.g. "SIGINT"
        """
        if self.requested:
            waited = self._clock() - self._first_at
            if waited < self._force_after:
                health_log.warning(f"Second stop request ({reason}) ignored: the step is still finishing. Ask again "
                                   f"after {self._force_after - waited:.0f} s to quit at once")
                return
            health_log.warning(f"Stop requested again ({reason}) after {waited:.0f} s; quitting at once without "
                               "finishing the step")
            self._exit(1)
            return
        self.requested, self.reason, self._first_at = True, reason, self._clock()
        health_log.info(f"Stop requested ({reason}); finishing the current step first")

def install_stop_handlers(stop: StopFlag, signal_module=signal):
    """Make Ctrl+C, SIGTERM and (on Windows) SIGBREAK set the stop flag instead of raising

    Parameters:
        stop (StopFlag): The flag the loop checks
        signal_module: The signal module or a fake
    """
    for name in STOP_SIGNALS:
        number = getattr(signal_module, name, None)
        if number is not None:
            signal_module.signal(number, lambda signum, frame, name=name: stop.request(name))

class Loop:
    """Run tick(now) once per CYCLE_SECONDS boundary until the stop flag is set

    A tick that runs past the next boundary skips it (ticks never stack up); overrun_alert_count overruns in a row
    alert once, and the first tick on time again alerts the recovery. A tick that raises is logged with its
    traceback and alerted once until ticks run cleanly again; the loop goes on.
    """

    def __init__(self, tick, *, cycle_seconds: int, overrun_alert_count: int, stop: StopFlag, now=utc_now,
                 sleep=time.sleep, poll_seconds: float = SHUTDOWN_POLL_SECONDS, alert=partial(send, "critical")):
        self.tick = tick
        self.cycle_seconds = cycle_seconds
        self.overrun_alert_count = overrun_alert_count
        self.stop = stop
        self.now, self.sleep, self.poll_seconds, self.alert = now, sleep, poll_seconds, alert
        self.watch = ChangeLog(health_log)
        self.overruns = 0

    def run(self):
        """Tick until the stop flag is set; returns after the step that was running when it was set"""
        while not self.stop.requested:
            started = self.now()
            self._run_tick(started)
            finished = self.now()
            if finished >= next_tick(started, self.cycle_seconds):
                self._overran(started, finished)
            else:
                self._on_time()
            self._wait_until(next_tick(finished, self.cycle_seconds))

    def _run_tick(self, now):
        """Run one tick; a bug is logged, counted and alerted on change, never raised"""
        try:
            self.tick(now)
        except Exception as error:
            message = (f"A tick failed: {type(error).__name__}: {error}. The bot keeps running and tries again on "
                       "the next tick.")
            if self.watch.failed("tick", message, self.alert):
                health_log.error("Tick failed", exc_info=error)
            return
        self.watch.recovered("tick", "Ticks run cleanly again.", self.alert)

    def _overran(self, started, finished):
        """Log the skipped tick and alert once the overruns in a row reach the count"""
        self.overruns += 1
        seconds = (finished - started).total_seconds()
        health_log.warning(f"The tick at {started:%H:%M:%S} UTC took {seconds:.1f} s, past the next tick; that tick "
                           f"is skipped ({self.overruns} in a row)")
        if self.overruns >= self.overrun_alert_count:
            self.watch.failed("overrun", f"Cycles ran over CYCLE_SECONDS ({self.cycle_seconds} s) {self.overruns} "
                              f"times in a row (last {seconds:.1f} s); the ticks they ran over are skipped.",
                              self.alert)

    def _on_time(self):
        """Reset the overrun count and alert the recovery if an overrun alert went out"""
        self.overruns = 0
        self.watch.recovered("overrun", "Cycles finish on time again.", self.alert)

    def _wait_until(self, moment):
        """Sleep until moment in short pieces, so a stop request is seen within poll_seconds"""
        while not self.stop.requested:
            left = (moment - self.now()).total_seconds()
            if left <= 0:
                return
            self.sleep(min(left, self.poll_seconds))
