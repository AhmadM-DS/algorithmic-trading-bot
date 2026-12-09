"""
test_app_entry_points.py
Unit tests for main.py and fill_stream.py on top of app.boot: each builds its clients for the booted account, the bot
passes its stop flag and strategy problems in, a stop during boot builds nothing, and a refusal exits 78
"""

#Standard Library
from functools import partial
import sys
import threading

#Third Party Libraries
import pytest

#Local Imports
import fill_stream
import logger
import main
from app import Booted, Environment, StreamUpkeep
from app.settings_check import AppSettings
from config.constants import DEFAULT_FILTERS

DEV = Environment(name="dev", trading_mode="paper", settings_file=".env.dev")
PROD_LIVE = Environment(name="prod", trading_mode="live", settings_file=".env")
SETTINGS = AppSettings(buy_order="strategy_priority", strategy_priority=(), market_data_plan="delayed", profile={},
                       cycle_seconds=60, premarket_job_time=None, failed_report_time=None, overrun_alert_count=3,
                       calendar_margin_days=10, screener_max_seconds=25, data_max_calls=150)

class Boot:
    """Stands in for app.boot: keeps what it got and returns a Booted for env, or None (a stop during the wait)"""

    def __init__(self, env=DEV, stopped=False):
        self.env, self.stopped = env, stopped
        self.calls = []

    def __call__(self, process, argv, **options):
        self.calls.append((process, argv, options))
        if self.stopped:
            return None
        return Booted(env=self.env, settings=SETTINGS, health_reader="reader", git_commit="c" * 40,
                      api_key="fake-key", secret_key="fake-secret")

class Recorder:
    """Stands in for a client builder, run_bot or FillStream: keeps each call and returns a marker"""

    def __init__(self, returns):
        self.returns = returns
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.returns

class Stream:
    """Stands in for FillStream: keeps how it was built and whether it ran"""

    def __init__(self, broker, api_key, secret_key, paper, *, process):
        self.built = (broker.client, api_key, secret_key, paper, process)
        self.ran = False

    def run(self, *, upkeep, stop):
        self.ran = True
        self.upkeep, self.stop = upkeep, stop
        Stream.last = self
        return "SIGINT"

def run_stream(boot=None, build_trading=None, stops=None):
    """Run fill_stream._run with boot, the client builder, the stream, the stop handlers and the stop record faked"""
    flags = []
    fill_stream._run(["--env", "dev"], start=boot or Boot(), build_trading=build_trading or Recorder("trading client"),
                     stream=Stream, install=flags.append,
                     record_stop=lambda reporter, process, reason: (stops if stops is not None else []).append(
                         (process, reason)))
    return flags

def run_main(boot):
    """Run main._run with boot, the client builders, run_bot and the stop handlers faked; return the fakes"""
    fakes = {"build_trading": Recorder("trading client"), "build_data": Recorder("data client"),
             "run": Recorder(None), "flags": []}
    main._run(["--env", "dev"], start=boot, build_trading=fakes["build_trading"], build_data=fakes["build_data"],
              run=fakes["run"], install=fakes["flags"].append, strategy_classes=[])
    return fakes

def test_bot_builds_paper_clients_with_the_booted_keys():
    """Build the trading and data clients for the paper account with the keys boot found"""
    fakes = run_main(Boot())

    assert fakes["build_trading"].calls == [((), {"api_key": "fake-key", "secret_key": "fake-secret", "paper": True})]
    assert fakes["build_data"].calls == [((), {"api_key": "fake-key", "secret_key": "fake-secret", "max_calls": 150})]

def test_bot_screens_with_the_default_filters_and_the_time_limit(monkeypatch):
    """Screen with DEFAULT_FILTERS and SCREENER_MAX_SECONDS from the checked settings (6.6 D3)"""
    calls = []
    monkeypatch.setattr(main, "screen", lambda filters, max_seconds: calls.append((filters, max_seconds)))
    fakes = run_main(Boot())
    (services, _), _ = fakes["run"].calls[0]

    services.screen()

    assert calls == [(DEFAULT_FILTERS, 25)]

def test_bot_boots_with_its_installed_stop_flag_and_strategy_problems():
    """Hand boot the argv, the stop flag the handlers were installed on, and the strategy problems"""
    boot = Boot()

    fakes = run_main(boot)

    process, argv, options = boot.calls[0]
    assert (process, argv) == ("bot", ["--env", "dev"])
    assert options == {"stop": fakes["flags"][0], "extra_problems": []}

def test_bot_runs_with_the_booted_settings_commit_and_trading_mode():
    """Give run_bot the clients, the upper-case trading mode, the commit, the settings, the reader and the flag"""
    fakes = run_main(Boot())

    (services, settings), options = fakes["run"].calls[0]
    assert (services.trading_client, services.data_client, services.trading_mode, services.git_commit) == (
        "trading client", "data client", "PAPER", "c" * 40)
    assert (settings, options) == (SETTINGS, {"health_reader": "reader", "stop": fakes["flags"][0]})

def test_live_bot_builds_live_clients():
    """Build live clients (paper=False) with trading mode LIVE"""
    fakes = run_main(Boot(env=PROD_LIVE))

    assert fakes["build_trading"].calls[0][1]["paper"] is False
    assert fakes["run"].calls[0][0][0].trading_mode == "LIVE"

def test_bot_stopped_during_boot_builds_nothing():
    """Build no client and never run the bot when boot returns None (a stop during the wait)"""
    fakes = run_main(Boot(stopped=True))

    assert (fakes["build_trading"].calls, fakes["run"].calls) == ([], [])

def test_refused_bot_exits_78_without_a_crash_report(monkeypatch):
    """Let the refusal's exit 78 through main() untouched: it isn't reported as a crash"""
    crashes = []
    monkeypatch.setattr(main, "report_crash", lambda process, error: crashes.append(error))
    monkeypatch.setattr(main, "_run", partial(main._run, install=lambda flag: None))

    with pytest.raises(SystemExit) as stopped:
        main.main(["--env", "staging"])

    assert (stopped.value.code, crashes) == (78, [])

def test_fill_stream_runs_for_the_booted_account():
    """Boot with no stop flag, then build the broker and the stream with the booted keys and account"""
    boot, build_trading = Boot(), Recorder("trading client")

    run_stream(boot, build_trading)

    assert boot.calls == [("fill_stream", ["--env", "dev"], {})]
    assert build_trading.calls == [((), {"api_key": "fake-key", "secret_key": "fake-secret", "paper": True})]
    assert (Stream.last.built, Stream.last.ran) == (("trading client", "fake-key", "fake-secret", True, "fill_stream"),
                                                    True)

def test_fill_stream_runs_its_upkeep_with_the_booted_reader_and_its_client():
    """Hand the stream an upkeep with the booted health reader and settings and the stream's own trading client"""
    run_stream()

    upkeep = Stream.last.upkeep
    assert isinstance(upkeep, StreamUpkeep)
    assert (upkeep.health_reader, upkeep.clients, upkeep.settings) == ("reader", ("trading client",), SETTINGS)

def test_live_fill_stream_uses_the_live_account():
    """Build the live broker and stream (paper=False) for a live run"""
    build_trading = Recorder("trading client")

    run_stream(Boot(env=PROD_LIVE), build_trading)

    assert build_trading.calls[0][1]["paper"] is False and Stream.last.built[3] is False

def test_fill_stream_stops_cleanly_on_a_stop_signal_and_records_why():
    """Install the stop handlers on the flag the stream checks, and record the clean stop with its reason"""
    stops = []

    flags = run_stream(stops=stops)

    assert flags == [Stream.last.stop]
    assert stops == [("fill_stream", "SIGINT")]

@pytest.mark.parametrize("entry", [main, fill_stream])
def test_each_process_masks_tracebacks_nothing_caught(monkeypatch, entry):
    """Install the masking excepthook first, so a crash's traceback on stderr hides every secret"""
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    monkeypatch.setattr(entry, "_run", lambda argv: None)

    entry.main([])

    assert sys.excepthook is logger.write_uncaught

def test_refused_fill_stream_exits_78_without_a_crash_report(monkeypatch):
    """Let the fill stream's refusal exit 78 through main() untouched"""
    crashes = []
    monkeypatch.setattr(fill_stream, "report_crash", lambda process, error: crashes.append(error))

    with pytest.raises(SystemExit) as stopped:
        fill_stream.main(["--env", "staging"])

    assert (stopped.value.code, crashes) == (78, [])
