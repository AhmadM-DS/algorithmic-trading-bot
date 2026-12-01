"""
test_logger_masking.py
Unit tests for hiding secrets in log lines and messages: values handed to logger.mask and the DB_USER setting
"""

#Standard Library
import logging
import sys
import threading

#Local Imports
import logger
from logger import install_excepthook, mask, mask_filter, redact, write_uncaught

HOOK = "https://discord.com/api/webhooks/123/fake-webhook-token"

def test_masked_value_is_hidden():
    """Replace a masked value wherever it shows up in the text"""
    mask("fake-alpaca-secret-1")

    text = redact("login with fake-alpaca-secret-1 failed")

    assert text == "login with ******** failed"

def test_text_without_a_masked_value_is_unchanged():
    """Leave text alone when no masked value is in it"""
    mask("fake-alpaca-secret-1")

    assert redact("nothing to hide") == "nothing to hide"

def test_longer_value_is_hidden_before_a_part_of_it():
    """Hide a whole webhook URL as one marker even when its token part is masked too"""
    mask("fake-webhook-token")
    mask(HOOK)

    text = redact(f"posting to {HOOK} failed")

    assert text == "posting to ******** failed"

def test_part_of_a_value_is_hidden_on_its_own():
    """Hide the webhook token when it shows up without the rest of the URL"""
    mask("fake-webhook-token")

    assert redact("token fake-webhook-token refused") == "token ******** refused"

def test_blank_value_is_not_masked():
    """Ignore an empty or blank value, which would otherwise hide every gap in the text"""
    mask("")
    mask("   ")

    assert redact("a b") == "a b"

def test_value_too_short_to_mask_is_left_out():
    """Leave out a value shorter than MIN_MASK_CHARS, which would hide ordinary letters everywhere; say so"""
    masked = mask("abc")

    assert (masked, redact("a b c abc")) == (False, "a b c abc")

def test_value_long_enough_is_masked_and_says_so():
    """Return True for a value it now hides"""
    assert mask("fake-alpaca-secret-1") is True

def test_traceback_text_is_masked(caplog):
    """Hide a masked value in an exception's traceback as well as in the message"""
    mask("fake-alpaca-secret-1")
    record = logging.LogRecord("health", logging.ERROR, __file__, 1, "login failed", None,
                               (ValueError, ValueError("bad key fake-alpaca-secret-1"), None))

    mask_filter.filter(record)

    assert "fake-alpaca-secret-1" not in record.exc_text
    assert "bad key ********" in record.exc_text

def test_stack_text_is_masked():
    """Hide a masked value in a record's stack text (stack_info=True) as well"""
    mask("fake-alpaca-secret-1")
    record = logging.LogRecord("health", logging.WARNING, __file__, 1, "checking", None, None)
    record.stack_info = "Stack (most recent call last):\n  login(\"fake-alpaca-secret-1\")"

    mask_filter.filter(record)

    assert record.stack_info == "Stack (most recent call last):\n  login(\"********\")"

def test_uncaught_traceback_is_masked():
    """Hide a masked value in the traceback of an exception nothing caught, which Python writes to stderr"""
    mask("fake-alpaca-secret-1")
    written = []
    try:
        raise ValueError("bad key fake-alpaca-secret-1")
    except ValueError:
        write_uncaught(*sys.exc_info(), write=written.append)

    text = "".join(written)
    assert "fake-alpaca-secret-1" not in text
    assert text.startswith("Traceback (most recent call last):")
    assert text.endswith("ValueError: bad key ********\n")

def test_installed_hook_masks_a_crash_of_the_process(monkeypatch, capsys):
    """Make sys.excepthook write the crash's traceback masked"""
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    mask("fake-alpaca-secret-1")
    install_excepthook()

    error = RuntimeError("login fake-alpaca-secret-1 refused")
    sys.excepthook(RuntimeError, error, None)

    assert capsys.readouterr().err == "RuntimeError: login ******** refused\n"

def test_installed_hook_masks_a_crash_of_a_thread(monkeypatch, capsys):
    """Make threading.excepthook write a crashed thread's name and traceback masked"""
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    mask("fake-alpaca-secret-1")
    install_excepthook()

    def crash():
        raise RuntimeError("login fake-alpaca-secret-1 refused")

    thread = threading.Thread(target=crash, name="stream")
    thread.start()
    thread.join()

    err = capsys.readouterr().err
    assert err.startswith("Exception in thread stream:\nTraceback (most recent call last):")
    assert err.endswith("RuntimeError: login ******** refused\n")

def test_masked_values_never_show_in_their_repr():
    """Show only how many values are masked, never the values"""
    mask("fake-alpaca-secret-1")

    shown = (repr(logger._masked), str(logger._masked))

    assert all("fake-alpaca-secret-1" not in text for text in shown)
    assert repr(logger._masked) == "<1 masked values>"

def test_db_user_setting_is_still_masked(monkeypatch):
    """Hide the DB_USER setting's value, which stays in the settings file"""
    monkeypatch.setenv("DB_USER", "fake-db-user")

    assert redact("login as fake-db-user") == "login as ********"

def test_log_filter_hides_masked_values_in_a_record():
    """Hide a masked value in a log record's message before any handler writes it"""
    mask("fake-alpaca-secret-1")
    record = logging.LogRecord("health", logging.WARNING, __file__, 1, "key %s refused", ("fake-alpaca-secret-1",),
                               None)

    mask_filter.filter(record)

    assert record.getMessage() == "key ******** refused"
