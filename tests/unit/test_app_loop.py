"""
test_app_loop.py
Unit tests for the app loop: ticks on boundaries, the overrun guard, bugs that don't stop the loop, and the stop flag
"""

#Standard Library
from datetime import datetime, timedelta, timezone

#Local Imports
from app.loop import Loop, StopFlag, install_stop_handlers

START = datetime(2026, 11, 30, 15, 0, 10, tzinfo=timezone.utc)

class FakeClock:
    """A clock that only moves when the test (a tick) or sleep moves it"""

    def __init__(self, now=START):
        self.now_value = now
        self.slept = []

    def now(self) -> datetime:
        return self.now_value

    def sleep(self, seconds: float):
        self.slept.append(seconds)
        self.now_value += timedelta(seconds=seconds)

class Ticks:
    """A tick function that records when it ran, takes `durations` seconds each (default 1), and stops the loop
    after `count` ticks"""

    def __init__(self, clock: FakeClock, stop: StopFlag, count: int, durations=(), errors=()):
        self.clock, self.stop, self.count = clock, stop, count
        self.durations, self.errors = list(durations), dict(errors)
        self.times = []

    def __call__(self, now: datetime):
        self.times.append(now)
        self.clock.now_value += timedelta(seconds=self.durations.pop(0) if self.durations else 1)
        if len(self.times) >= self.count:
            self.stop.request("test")
        if len(self.times) in self.errors:
            raise self.errors[len(self.times)]

def run_loop(count: int, durations=(), errors=(), overrun_alert_count=2, now=START) -> tuple:
    """Run a Loop on a fake clock until `count` ticks ran; return (tick times, alerts, clock)"""
    clock, stop, alerts = FakeClock(now), StopFlag(), []
    ticks = Ticks(clock, stop, count, durations, errors)
    loop = Loop(ticks, cycle_seconds=60, overrun_alert_count=overrun_alert_count, stop=stop, now=clock.now,
                sleep=clock.sleep, poll_seconds=1, alert=alerts.append)
    loop.run()
    return ticks.times, alerts, clock

def test_first_tick_runs_at_once_then_on_minute_boundaries():
    """Run the first tick straight away, then each one on the next whole minute"""

    times, _, _ = run_loop(3)

    assert times == [START, datetime(2026, 11, 30, 15, 1, tzinfo=timezone.utc),
                     datetime(2026, 11, 30, 15, 2, tzinfo=timezone.utc)]

def test_overrun_skips_the_missed_tick():
    """Skip the tick a long cycle ran over, so ticks never stack up"""

    times, _, _ = run_loop(2, durations=[75])

    assert times[1] == datetime(2026, 11, 30, 15, 2, tzinfo=timezone.utc)

def test_one_overrun_is_only_logged(caplog):
    """Log a single overrun without an alert"""
    caplog.set_level("WARNING", logger="health")

    _, alerts, _ = run_loop(3, durations=[75, 1, 1])

    assert alerts == []
    assert "skipped" in caplog.text

def test_repeated_overruns_alert_once_and_recover_once():
    """Alert once when overruns reach the count in a row, and once when a cycle is on time again"""

    _, alerts, _ = run_loop(5, durations=[75, 75, 75, 1, 1])

    assert len(alerts) == 2
    assert alerts[0].startswith("Cycles ran over CYCLE_SECONDS (60 s) 2 times in a row")
    assert alerts[1].startswith("Cycles finish on time again")

def test_bug_in_a_tick_alerts_once_and_the_loop_goes_on():
    """Alert once for a tick that raises, keep ticking, and say when ticks work again"""

    times, alerts, _ = run_loop(4, errors={1: RuntimeError("boom"), 2: RuntimeError("boom")})

    assert len(times) == 4
    assert len(alerts) == 2
    assert "RuntimeError: boom" in alerts[0]
    assert alerts[1].startswith("Ticks run cleanly again")

def test_stop_during_the_wait_ends_the_loop_within_a_poll():
    """Notice a stop asked for while waiting for the next tick within one poll, not a whole cycle"""
    clock, stop = FakeClock(), StopFlag()
    ran = []

    def sleep(seconds):
        clock.sleep(seconds)
        if len(clock.slept) == 3:
            stop.request("SIGTERM")

    Loop(lambda now: ran.append(now), cycle_seconds=60, overrun_alert_count=3, stop=stop, now=clock.now,
         sleep=sleep, poll_seconds=1, alert=lambda message: None).run()

    assert (len(ran), clock.slept) == (1, [1, 1, 1])

def test_stop_flag_records_the_first_reason():
    """Remember why the bot was asked to stop"""
    stop = StopFlag()

    stop.request("SIGINT")

    assert (stop.requested, stop.reason) == (True, "SIGINT")

def test_second_stop_request_after_the_wait_quits_at_once(caplog):
    """Quit straight away on a second request made force_after_seconds or more after the first, and log it"""
    exits, clock = [], [100.0]
    stop = StopFlag(exit=exits.append, clock=lambda: clock[0], force_after_seconds=30)

    stop.request("SIGINT")
    clock[0] += 30
    stop.request("SIGINT")

    assert exits == [1]
    assert "quitting at once" in caplog.text

def test_second_stop_request_too_soon_is_ignored(caplog):
    """Ignore a second request within force_after_seconds (a double press could cut a close between cancelling
    its stop and target and sending the sell), and say when one would work"""
    exits, clock = [], [100.0]
    stop = StopFlag(exit=exits.append, clock=lambda: clock[0], force_after_seconds=30)

    stop.request("SIGINT")
    clock[0] += 29
    stop.request("SIGINT")

    assert (exits, stop.requested) == ([], True)
    assert "ignored" in caplog.text

def test_handlers_set_the_flag_instead_of_raising():
    """Install a handler per stop signal the system has that only sets the flag"""
    installed = {}

    class FakeSignal:
        SIGINT, SIGTERM = 2, 15

        @staticmethod
        def signal(number, handler):
            installed[number] = handler

    stop = StopFlag()
    install_stop_handlers(stop, signal_module=FakeSignal)
    installed[2](2, None)

    assert (sorted(installed), stop.reason) == ([2, 15], "SIGINT")

def test_overruns_that_are_not_in_a_row_never_alert():
    """Reset the count on a tick on time, so two overruns with one on-time tick between them don't alert"""

    _, alerts, _ = run_loop(3, durations=[75, 1, 75])

    assert alerts == []

def test_second_overrun_streak_after_recovery_alerts_again():
    """Alert again for a new streak after the recovery: break, back, break, back"""

    _, alerts, _ = run_loop(7, durations=[75, 75, 1, 75, 75, 1, 1])

    assert [alert.split(" ")[0] for alert in alerts] == ["Cycles", "Cycles", "Cycles", "Cycles"]
    assert ["on time" in alert for alert in alerts] == [False, True, False, True]

def test_tick_ending_exactly_on_the_next_boundary_is_an_overrun(caplog):
    """Count a tick that ends exactly on the next boundary as an overrun (that tick can't run any more)"""
    caplog.set_level("WARNING", logger="health")

    times, _, _ = run_loop(2, durations=[50])

    assert times[1] == datetime(2026, 11, 30, 15, 2, tzinfo=timezone.utc)
    assert "skipped" in caplog.text
