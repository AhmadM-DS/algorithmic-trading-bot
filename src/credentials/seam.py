"""
seam.py
The one place that reads secrets: from the store SECRETS_SOURCE names, kept once found, masked in every log line and
alert
"""

#Standard Library
from urllib.parse import urlsplit

#Local Imports
from config.constants import MIN_MASK_CHARS
from credentials.stores import STORES, service_name
from logger import ChangeLog, health_log, mask

SECRET_NAMES = ("ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER", "ALPACA_API_KEY_LIVE", "ALPACA_SECRET_KEY_LIVE",
                "DB_PASSWORD", "DISCORD_BOT_TOKEN", "DISCORD_CRITICAL_HOOK", "FMP_API_KEY")
RETIRED_SECRET_NAMES = ("DISCORD_TRADES_HOOK", "DISCORD_ROUTINE_HOOK")
WEBHOOK_NAME = "DISCORD_CRITICAL_HOOK"
NOT_CONFIGURED = "no secret store (credentials.configure wasn't called)"

class MissingSecret(Exception):
    """Raised by require() when a secret isn't in the store or the store can't be reached"""

def alpaca_key_names(trading_mode: str) -> tuple:
    """Return the names of the Alpaca key and secret for one trading mode

    Parameters:
        trading_mode (str): "paper" or "live", any case

    Returns:
        (key name, secret name), e.g. ("ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER")
    """
    suffix = trading_mode.strip().upper()
    return f"ALPACA_API_KEY_{suffix}", f"ALPACA_SECRET_KEY_{suffix}"

def _webhook_token(url: str) -> str | None:
    """Return the last part of a webhook URL's path (Discord's token), or None when the path has fewer than two
    parts"""
    parts = [part for part in urlsplit(url).path.split("/") if part]
    return parts[-1] if len(parts) >= 2 else None

class NoStore:
    """The store before configure: holds nothing, so every secret reads as missing"""
    where = NOT_CONFIGURED

    def read(self, name: str) -> None:
        """Return None: nothing is stored here"""
        return None

NO_STORE = NoStore()

class Credentials:
    """Reads secrets from one store; a found value is kept and masked, a missing one is asked for again next time

    A missing or blank secret and any error from the store (unreachable, locked, a Windows credential error the
    keyring library doesn't wrap, a bug) all read as None, logged once until the secret is found; a store error also
    logs its traceback. A store is swappable code, so nothing it raises may crash startup or drop an alert, and the
    seam never needs to know which library a store uses.
    """

    def __init__(self, store=NO_STORE):
        self.store = store
        self.found = {}
        self.watch = ChangeLog(health_log)

    @property
    def where(self) -> str:
        """Say where secrets are read from (never a value)"""
        return self.store.where

    def get(self, name: str) -> str | None:
        """Return the secret, or None when it's missing, blank or the store can't be read"""
        if name not in SECRET_NAMES:
            raise ValueError(f"Unknown secret {name!r}. Expected one of {list(SECRET_NAMES)}")
        if name in self.found:
            return self.found[name]
        try:
            value = self.store.read(name)
        except Exception as error:
            if self.watch.failed(name, f"{name} isn't in {self.where}: the store couldn't be read "
                                       f"({type(error).__name__}: {error}); asked again next time it's needed"):
                health_log.error(f"Reading {name} from {self.where} failed", exc_info=error)
            return None
        if value is None or not value.strip():
            self.watch.failed(name, f"{name} isn't in {self.where} (no entry, or it's blank); asked again next "
                                    "time it's needed")
            return None
        self._mask(name, value)
        self.found[name] = value
        self.watch.recovered(name, f"{name} found in {self.where}")
        return value

    def require(self, name: str) -> str:
        """Return the secret, or raise MissingSecret when get() can't find it"""
        value = self.get(name)
        if value is None:
            raise MissingSecret(f"{name} isn't in {self.where} (no entry, or the store can't be reached). Set it "
                                "with scripts/set_secrets.py")
        return value

    def _mask(self, name: str, value: str):
        """Hide the value, and a webhook's token part on its own, in every later log line and alert; warn when the
        value is too short to hide"""
        if not mask(value):
            health_log.warning(f"{name} is too short to mask (under {MIN_MASK_CHARS} characters), so it isn't hidden "
                               "in logs and alerts; use a longer one")
        if name == WEBHOOK_NAME:
            token = _webhook_token(value)
            if token:
                mask(token)

_current = Credentials()

def configure(environment: str, source: str):
    """Point the seam at one environment's secrets; called first in each process, never on import

    Forgets every value kept from an earlier configure.

    Parameters:
        environment (str): "dev", "test" or "prod"; picks the service noctis-<environment>
        source (str): SECRETS_SOURCE from the settings file, one of STORES

    Raises:
        ValueError if source isn't one of STORES
    """
    global _current
    if source not in STORES:
        raise ValueError(f"Unknown SECRETS_SOURCE {source!r}. Expected one of {list(STORES)}")
    _current = Credentials(STORES[source](service_name(environment)))

def get(name: str) -> str | None:
    """Return one secret, or None when it's missing or the store can't be reached (logged once until found)

    Parameters:
        name (str): One of SECRET_NAMES

    Returns:
        The value (masked from now on), or None

    Raises:
        ValueError if name isn't one of SECRET_NAMES
    """
    return _current.get(name)

def require(name: str) -> str:
    """Return one secret for a caller that can't go on without it

    Parameters:
        name (str): One of SECRET_NAMES

    Returns:
        The value (masked from now on)

    Raises:
        MissingSecret if it's missing or the store can't be reached
    """
    return _current.require(name)

def is_configured() -> bool:
    """Return True once configure has pointed the seam at a store"""
    return _current.store is not NO_STORE

def where() -> str:
    """Return where secrets are read from, e.g. "the keyring (service 'noctis-dev')", for messages"""
    return _current.where
