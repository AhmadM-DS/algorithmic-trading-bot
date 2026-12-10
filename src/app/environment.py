"""
environment.py
Pick the environment (dev / test / prod), load its settings file, point credentials at its secrets, and refuse to
start on an identity problem: the only deliberate stops at startup
"""

#Standard Library
from dataclasses import dataclass
from functools import partial
import os
from pathlib import Path
import sys

#Third Party Libraries
from dotenv import dotenv_values

#Local Imports
import credentials
from config.constants import (DEFAULT_ENVIRONMENT, DEV_DB_SERVERS, DISCORD_ROUTES, ENVIRONMENT_FILES,
                              ENVIRONMENT_VARIABLE, REFUSAL_SECRETS_SOURCE, REFUSED_EXIT_CODE)
from config.settings import ALLOWED_TRADING_MODES
from logger import health_log, mask
from notifications import configure as configure_notifications
from notifications import send
from storage.connections import DATABASE_SETTINGS, database_setting_problems

REPO_DIR = Path(__file__).resolve().parent.parent.parent
DEV_ENVIRONMENTS = ("dev", "test")
FILE_ONLY_SETTINGS = ("TRADING_MODE", "SECRETS_SOURCE") + DATABASE_SETTINGS
ENV_FLAG = "--env"

class IdentityError(Exception):
    """Raised when it isn't clear (or isn't safe) which environment, account or database the process would run
    against; the process refuses to start. trading_mode is the mode the settings file named, when it was read before
    the problem (None otherwise), so the refusal alert finds its Discord channel"""

    def __init__(self, message: str, trading_mode: str | None = None):
        super().__init__(message)
        self.trading_mode = trading_mode

@dataclass(frozen=True)
class Environment:
    """Which environment a process runs in, after its settings file loaded

    name is dev, test or prod; trading_mode is paper or live; problems are settings problems that don't stop the
    process (start_process records and alerts them).
    """
    name: str
    trading_mode: str
    settings_file: str
    problems: tuple = ()

    @property
    def discord(self) -> str:
        """The Discord environment its messages go to: dev for dev and test, else paper or live"""
        return "dev" if self.name in DEV_ENVIRONMENTS else self.trading_mode

    @property
    def label(self) -> str:
        """How startup rows and messages name it, e.g. "dev (paper)" """
        return f"{self.name} ({self.trading_mode})"

_current: Environment | None = None

def pick_environment(argv: list, environ=os.environ) -> str:
    """Return the environment name: the --env flag, else NOCTIS_ENV, else dev; never from a settings file

    Parameters:
        argv (list): The command-line arguments after the program name
        environ (dict): os.environ or a fake

    Returns:
        The name trimmed and lowercased; empty for a bare --env (loading refuses it)
    """
    for index, argument in enumerate(argv):
        if argument.startswith(f"{ENV_FLAG}="):
            return argument.split("=", 1)[1].strip().lower()
        if argument == ENV_FLAG:
            return argv[index + 1].strip().lower() if index + 1 < len(argv) else ""
    return (environ.get(ENVIRONMENT_VARIABLE) or DEFAULT_ENVIRONMENT).strip().lower()

def _read_settings(name: str, root: Path) -> tuple:
    """Return (settings file name, its values); raise IdentityError for an unknown environment or a missing file"""
    if name not in ENVIRONMENT_FILES:
        raise IdentityError(f"Unknown environment {name!r}. Expected one of {list(ENVIRONMENT_FILES)}")
    file_name = ENVIRONMENT_FILES[name]
    path = Path(root) / file_name
    if not path.is_file():
        raise IdentityError(f"{name}'s settings file {file_name} isn't in {Path(root)}")
    try:
        return file_name, dotenv_values(path, encoding="utf-8", interpolate=False)
    except (OSError, UnicodeDecodeError) as error:
        raise IdentityError(f"{name}'s settings file {file_name} couldn't be read ({type(error).__name__}: "
                            f"{error})") from error

def _pick(environ, setting: str, allowed, file_name: str) -> str:
    """Return a setting trimmed and lowercased when it's one of allowed; raise IdentityError otherwise"""
    raw = (environ.get(setting) or "").strip()
    if raw.lower() not in allowed:
        raise IdentityError(f"{setting} {raw!r} in {file_name} isn't one of {list(allowed)}")
    return raw.lower()

def _check_dev_guard(name: str, trading_mode: str, environ):
    """Refuse dev and test unless they run on paper against a server in DEV_DB_SERVERS"""
    if name not in DEV_ENVIRONMENTS:
        return
    if trading_mode != "paper":
        raise IdentityError(f"{name} runs only on paper; TRADING_MODE is {trading_mode!r}")
    server = (environ.get("DB_SERVER") or "").strip()
    if server.lower() not in [known.strip().lower() for known in DEV_DB_SERVERS]:
        raise IdentityError(f"{name} runs only against DEV_DB_SERVERS {DEV_DB_SERVERS}; DB_SERVER is {server!r}. "
                            "Add the server to DEV_DB_SERVERS in constants.py if it's a dev server")

def load_environment(name: str, *, root: Path = REPO_DIR, environ=os.environ,
                     configure=credentials.configure) -> Environment:
    """Load an environment's settings file into the environment variables and point credentials at its secrets

    Identity problems raise IdentityError, before anything connects: an unknown name, its settings file missing,
    TRADING_MODE not paper / live, an unknown SECRETS_SOURCE, or dev / test not on paper against a dev database
    server. Credentials are configured before the dev / test check, so its refusal alert can read the bot token.
    Anything else is a problem in the result and the process runs on: a secret left in the settings file (not
    loaded, masked; remove it) or a missing database setting.

    TRADING_MODE, SECRETS_SOURCE and the DB_* settings come from the settings file only: a value the shell already
    holds is dropped first, so a stray TRADING_MODE=live or DB_SERVER can't pick the account or database.

    Parameters:
        name (str): From pick_environment
        root (Path): The folder holding the settings files (the repository)
        environ (dict): os.environ or a fake; the settings file's values replace what's there
        configure (callable): credentials.configure or a fake

    Returns:
        The Environment

    Raises:
        IdentityError on an identity problem (the caller refuses to start)
    """
    file_name, values = _read_settings(name, root)
    for setting in FILE_ONLY_SETTINGS:
        environ.pop(setting, None)
    problems = []
    for setting, value in values.items():
        if setting in credentials.SECRET_NAMES:
            mask(value)
            problems.append(f"{setting} is in {file_name}, where it isn't read (secrets come from the secret "
                            "store); remove it")
        elif setting in credentials.RETIRED_SECRET_NAMES:
            mask(value)
            problems.append(f"{setting} is in {file_name} but isn't used any more; remove it")
        elif value is not None:
            environ[setting] = value
    trading_mode = _pick(environ, "TRADING_MODE", ALLOWED_TRADING_MODES, file_name)
    try:
        source = _pick(environ, "SECRETS_SOURCE", tuple(credentials.STORES), file_name)
        configure(name, source)
        _check_dev_guard(name, trading_mode, environ)
    except IdentityError as error:
        error.trading_mode = trading_mode
        raise
    problems += database_setting_problems(environ)
    return Environment(name=name, trading_mode=trading_mode, settings_file=file_name, problems=tuple(problems))

def refuse(process: str, error: IdentityError, *, notify=partial(send, "critical"), exit=sys.exit):
    """Stop a process that failed an identity check: log, one critical alert (through the bot, when its token can be
    read), then exit with REFUSED_EXIT_CODE, which systemd doesn't restart; nothing is written to the database

    Parameters:
        process (str): One of PROCESSES
        error (IdentityError): What failed
        notify (callable): Sends one critical message and returns whether it was posted; when it wasn't, the log
            says it's the only record
        exit (callable): sys.exit or a fake
    """
    message = (f"Noctis {process} refused to start: {error}. Nothing was written to the database; fix the setting and "
               "start it again.")
    health_log.critical(message)
    if not notify(message):
        health_log.error("The refusal alert wasn't posted to Discord; this log is its only record")
    exit(REFUSED_EXIT_CODE)

def refusal_channel(name: str, error: IdentityError) -> str:
    """Return the Discord environment a known environment's refusal goes to

    dev and test go to dev. prod goes to the trading mode its settings file named, or to live when it named none that
    could be read.

    Parameters:
        name (str): One of ENVIRONMENT_FILES
        error (IdentityError): The refusal

    Returns:
        "dev", "paper" or "live"
    """
    if name in DEV_ENVIRONMENTS:
        return "dev"
    return error.trading_mode or "live"

def _prepare_refusal_alert(process: str, name: str, error: IdentityError, configure, configure_notifications):
    """Set up a known environment's refusal alert: credentials at REFUSAL_SECRETS_SOURCE when the refusal came before
    its own store was set, then notifications at its Discord channels with the bot token from that store (saving
    nothing). An unknown name is left alone; a failure is logged and the refusal goes on, only logged"""
    if name not in ENVIRONMENT_FILES:
        return
    try:
        if not credentials.is_configured():
            configure(name, REFUSAL_SECRETS_SOURCE)
        configure_notifications(refusal_channel(name, error), credentials.get("DISCORD_BOT_TOKEN"), DISCORD_ROUTES,
                                process=process, save_failed=False)
    except Exception as failure:
        health_log.error(f"Couldn't set up the refusal alert ({type(failure).__name__}: {failure}); the refusal is "
                         "only logged", exc_info=failure)

def enter_environment(process: str, argv: list, *, environ=os.environ, load=load_environment,
                      configure=credentials.configure, configure_notifications=configure_notifications,
                      notify=partial(send, "critical"), exit=sys.exit) -> Environment:
    """Pick and load a process's environment, refusing to start (exit 78) on an identity problem

    A refusal that came before the environment's own store was set (a missing file, a bad TRADING_MODE or
    SECRETS_SOURCE) first points credentials at REFUSAL_SECRETS_SOURCE for a known environment name. Then
    notifications are set up for that environment's channels with the bot token from the store, so the alert goes to
    its critical channel (refusal_channel). An unknown name has no store or channel: its refusal is only logged.

    Parameters:
        process (str): One of PROCESSES
        argv (list): The command-line arguments after the program name
        environ (dict): os.environ or a fake, for NOCTIS_ENV
        load (callable): load_environment or a fake
        configure (callable): credentials.configure or a fake, for the refusal alert's store
        configure_notifications (callable): notifications.configure or a fake, for the refusal alert's channel
        notify (callable): Sends the refusal's critical message
        exit (callable): sys.exit or a fake

    Returns:
        The loaded Environment, also kept as this process's entered environment
    """
    global _current
    name = pick_environment(argv, environ)
    try:
        env = load(name)
    except IdentityError as error:
        _prepare_refusal_alert(process, name, error, configure, configure_notifications)
        refuse(process, error, notify=notify, exit=exit)
        return None
    _current = env
    return env

def entered() -> bool:
    """Return True once this process's environment passed its identity checks (enter_environment returned it)"""
    return _current is not None
