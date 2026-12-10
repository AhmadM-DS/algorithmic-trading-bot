"""
logger.py
Set up the log files and hide every secret value in what they write
"""

#Standard Library
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading
import time
import traceback
import os

#Local Imports
from config.constants import MIN_MASK_CHARS
from config.settings import MASK_ENV_VARS

BASE_DIR = Path(__file__).resolve().parent.parent
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

formatter = logging.Formatter(
    "%(asctime)s.%(msecs)03dZ %(levelname)-8s %(name)-8s %(module)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
formatter.converter = time.gmtime

MASK = "********"

class MaskedValues:
    """The secret values redact() hides; never shows them

    Longest first, so a value is hidden whole before a part of it.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._values = frozenset()
        self.ordered = ()

    def add(self, value: str):
        """Hide value from now on

        Parameters:
            value (str): The secret
        """
        with self._lock:
            self._values = self._values | {value}
            self.ordered = tuple(sorted(self._values, key=len, reverse=True))

    def __repr__(self) -> str:
        return f"<{len(self.ordered)} masked values>"

    __str__ = __repr__

_masked = MaskedValues()

def mask(value: str) -> bool:
    """Hide value in every log line and Discord message from now on

    A value shorter than MIN_MASK_CHARS (blank included) isn't hidden; the caller warns.

    Parameters:
        value (str): The secret

    Returns:
        True when the value is now hidden
    """
    if not isinstance(value, str) or len(value.strip()) < MIN_MASK_CHARS:
        return False
    _masked.add(value)
    return True

def redact(text):
    """Return text with every masked value and MASK_ENV_VARS value replaced by MASK

    Parameters:
        text (str): Any text

    Returns:
        The text with each secret hidden
    """
    for value in _masked.ordered:
        if value in text:
            text = text.replace(value, MASK)
    for name in MASK_ENV_VARS:
        value = os.environ.get(name)
        if value and value in text:
            text = text.replace(value, MASK)
    return text

class RedactFilter(logging.Filter):
    """Hide every masked value in a log record's message, traceback and stack"""

    def filter(self, record):
        """Hide the masked values in one record

        Parameters:
            record (LogRecord): The record about to be written

        Returns:
            True, so the record is always written
        """
        message = record.getMessage()
        record.args = None
        record.msg = redact(message)
        if record.exc_info:
            record.exc_text = redact(formatter.formatException(record.exc_info))
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True

def write_uncaught(exc_type, exc, tb, *, write=None):
    """Write the traceback of an exception nothing caught to stderr with every masked value hidden (sys.excepthook)

    Parameters:
        exc_type (type): The exception's class
        exc (BaseException): The exception
        tb (traceback | None): Its traceback
        write (callable | None): Takes the text; None writes to sys.stderr (skipped when there's none)
    """
    if write is None:
        if sys.stderr is None:
            return
        write = sys.stderr.write
    write(redact("".join(traceback.format_exception(exc_type, exc, tb))))

def _write_uncaught_in_thread(args):
    """threading.excepthook: the thread's name, then its traceback masked; a SystemExit is silent, as by default"""
    if args.exc_type is SystemExit or sys.stderr is None:
        return
    name = args.thread.name if args.thread is not None else threading.get_ident()
    sys.stderr.write(redact(f"Exception in thread {name}:\n"))
    write_uncaught(args.exc_type, args.exc_value, args.exc_traceback)

def install_excepthook():
    """Mask every traceback Python writes to stderr for an exception nothing caught, in any thread"""
    sys.excepthook = write_uncaught
    threading.excepthook = _write_uncaught_in_thread

mask_filter = RedactFilter()
error_handler = RotatingFileHandler(LOG_DIR / "errors.log", maxBytes=5000000, backupCount=3)
error_handler.setLevel(logging.WARNING)
error_handler.setFormatter(formatter)
error_handler.addFilter(mask_filter)
# On the root logger so it catches warnings from our loggers (they propagate up) and from libraries.
logging.getLogger().addHandler(error_handler)

def get_logger(name):
    """Return a logger that writes to logs/<name>.log and the console, with every masked value hidden

    Handlers are added only the first time a name is asked for.

    Parameters:
        name (str): The log's name, e.g. "trades"

    Returns:
        The logging.Logger
    """
    logger = logging.getLogger(name)

    if not logger.handlers:
        log_path = LOG_DIR / f"{name}.log"
        logger.setLevel(logging.INFO)

        handler = RotatingFileHandler(log_path, maxBytes=5000000, backupCount=3)
        handler.setFormatter(formatter)
        handler.addFilter(mask_filter)

        console = logging.StreamHandler()
        console.setFormatter(formatter)
        console.addFilter(mask_filter)

        logger.addHandler(handler)
        logger.addHandler(console)
    
    return logger

trades_log = get_logger("trades")
signals_log = get_logger("signals")
audit_log = get_logger("audit")
health_log = get_logger("health")
routine_log = get_logger("routine")
db_log = get_logger("db")
api_log = get_logger("api")

class ChangeLog:
    """Log a problem once when it starts and once when it ends, per key, never on every check (alert on change)"""

    def __init__(self, log):
        self.log = log
        self.failing = set()
        self.urgent = set()
        """The failures whose alerts went to critical, kept by the caller"""

    def __contains__(self, key) -> bool:
        return key in self.failing

    def failed(self, key, message: str, notify=None) -> bool:
        """Log message as a warning if key wasn't failing yet, and hand it to notify then

        Parameters:
            key (Hashable): What failed
            message (str): The message
            notify (callable | None): Sends the message on; it must never raise, since key is already marked failing

        Returns:
            True when this call logged
        """
        if key in self.failing:
            return False
        self.log.warning(message)
        self.failing.add(key)
        if notify is not None:
            notify(message)
        return True

    def recovered(self, key, message: str, notify=None) -> bool:
        """Log message as info if key was failing, and hand it to notify then

        Parameters:
            key (Hashable): What recovered
            message (str): The message
            notify (callable | None): Sends the message on; it must never raise

        Returns:
            True when this call logged
        """
        if key not in self.failing:
            return False
        self.log.info(message)
        self.failing.discard(key)
        if notify is not None:
            notify(message)
        return True

    def update(self, key, ok: bool, broken: str, back: str, notify=None) -> bool:
        """Record one check of key: failed with the broken message when not ok, recovered with the back one when ok

        Parameters:
            key (Hashable): What was checked
            ok (bool): Whether it works now
            broken (str): The message when it starts failing
            back (str): The message when it works again
            notify (callable | None): Sends the message on; it must never raise

        Returns:
            True when this call logged
        """
        return self.recovered(key, back, notify) if ok else self.failed(key, broken, notify)

    def clear(self):
        """Forget every failure, so each is logged again the next time"""
        self.failing.clear()

    def forget(self, key):
        """Forget one failure without logging, so it's logged again the next time

        Parameters:
            key (Hashable): The failure whose problem stopped coming up
        """
        self.failing.discard(key)
