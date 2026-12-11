"""
test_app_build.py
Unit tests for what main.py builds at startup: the commit it runs and one instance of each strategy class
"""

#Standard Library
import importlib
import subprocess
from types import SimpleNamespace

#Local Imports
from app.startup import build_strategies, read_git_commit, report_crash

class Good:
    """A strategy class that builds"""
    NAME = "good"

class Broken:
    """A strategy class whose setup raises"""

    def __init__(self):
        raise RuntimeError("bad setup")

def test_entry_points_import_without_running():
    """Import main.py and fill_stream.py (every name they use exists) without starting anything"""
    entry_points = [importlib.import_module(name) for name in ("main", "fill_stream")]

    assert [module.PROCESS for module in entry_points] == ["bot", "fill_stream"]

def test_commit_is_read_from_git():
    """Return git's commit hash, without the trailing newline"""
    run = lambda *args, **kwargs: SimpleNamespace(stdout="a" * 40 + "\n")

    assert read_git_commit(run=run) == "a" * 40

def test_commit_is_unknown_when_git_fails(caplog):
    """Return "unknown" and log why when git can't be run or fails"""
    def missing(*args, **kwargs):
        raise FileNotFoundError("git")

    def failing(*args, **kwargs):
        raise subprocess.CalledProcessError(128, "git")

    assert (read_git_commit(run=missing), read_git_commit(run=failing)) == ("unknown", "unknown")
    assert "git" in caplog.text

def test_commit_that_does_not_fit_its_column_is_unknown():
    """Return "unknown" for an answer that isn't a 40-character hash (signals.git_commit is NVARCHAR(40))"""
    run = lambda *args, **kwargs: SimpleNamespace(stdout="fatal: not a git repository\n")

    assert read_git_commit(run=run) == "unknown"

def test_each_strategy_class_is_built_once():
    """Build one instance of each class in order"""

    strategies, problems = build_strategies([Good])

    assert ([type(strategy) for strategy in strategies], problems) == ([Good], [])

def test_strategy_class_that_fails_to_build_is_skipped_and_reported():
    """Skip a class whose constructor raises, report it, and still build the others"""

    strategies, problems = build_strategies([Broken, Good])

    assert [type(strategy) for strategy in strategies] == [Good]
    assert problems == ["Strategy class Broken couldn't be built (RuntimeError: bad setup); it's skipped"]

def test_crash_outside_the_loop_is_alerted_with_its_error(caplog):
    """Send one critical alert naming the process and the error, and log the traceback"""
    sent = []

    report_crash("bot", RuntimeError("bad key"), notify=sent.append, connect=database_down, entered=lambda: True)

    assert sent == ["Noctis bot stopped on an error outside the loop: RuntimeError: bad key. It isn't running; "
                    "check the log and start it again."]
    assert "bad key" in caplog.text

def database_down():
    """A connect that always fails, as when the database is the reason for the crash"""
    raise ConnectionError("database down")

def test_crash_alert_goes_out_when_its_row_cant_be_saved(caplog):
    """Still alert, and never raise, when the bot_crashed row can't be saved"""
    sent = []

    report_crash("bot", RuntimeError("bad key"), notify=sent.append, connect=database_down, entered=lambda: True)

    assert len(sent) == 1
    failures = [record for record in caplog.records if "Couldn't save bot_events bot_crashed" in record.message]
    assert len(failures) == 1 and failures[0].exc_info is not None

def connect_not_allowed():
    """A connect the test says must never be called"""
    raise AssertionError("connected before the environment was entered")

def test_crash_before_the_environment_is_entered_alerts_and_saves_nothing(caplog):
    """Alert, but never connect to a database the identity checks haven't approved yet"""
    sent = []

    report_crash("bot", RuntimeError("bad key"), notify=sent.append, connect=connect_not_allowed,
                 entered=lambda: False)

    assert len(sent) == 1
    assert "bot crash not saved in bot_events: the environment wasn't entered yet" in caplog.text
