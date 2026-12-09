"""
boot.py
Start a Noctis process the same way for the bot and the fill stream: its environment, the secrets it needs, the
startup record, then the wait for its Alpaca keys
"""

#Standard Library
from dataclasses import dataclass, field
import time

#Local Imports
import credentials
from app.environment import Environment, enter_environment
from app.settings_check import AppSettings
from app.startup import Reporter, read_git_commit, start_process, stop_process
from config.constants import SECRET_RETRY_SECONDS, SHUTDOWN_POLL_SECONDS
from logger import health_log
from notifications import send

PROCESS_SECRETS = {"bot": ("DB_PASSWORD", "DISCORD_BOT_TOKEN", "DISCORD_CRITICAL_HOOK", "FMP_API_KEY"),
                   "fill_stream": ("DB_PASSWORD", "DISCORD_BOT_TOKEN", "DISCORD_CRITICAL_HOOK")}
ALPACA_EFFECTS = {"bot": "the bot waits for the Alpaca keys, checking every {seconds} s; until they're set nothing "
                         "trades and no exits run (Alpaca's stop and target orders still protect open positions)",
                  "fill_stream": "the fill_stream waits for the Alpaca keys, checking every {seconds} s; fills are "
                                 "recorded once they're set (the catch-up finds the ones it missed)"}
SECRET_EFFECTS = {"DB_PASSWORD": "the database can't be reached; every database step retries each tick until it's set",
                  "DISCORD_BOT_TOKEN": "Discord messages go out only through the critical webhook (critical) or the "
                                       "log (the rest); the token is read at startup, so restart the process once "
                                       "it's set",
                  "DISCORD_CRITICAL_HOOK": "critical alerts have no fallback when the bot token fails",
                  "FMP_API_KEY": "the screener can't run; strategies see the popular fill and the tickers they "
                                 "hold, and the screen is tried again every SCREEN_RETRY_MINUTES"}

def process_secrets(process: str, trading_mode: str) -> tuple:
    """Return the secrets a process reads: its mode's Alpaca keys, then its own (PROCESS_SECRETS)

    Parameters:
        process (str): One of PROCESSES
        trading_mode (str): "paper" or "live"

    Returns:
        The names, Alpaca keys first
    """
    return credentials.alpaca_key_names(trading_mode) + PROCESS_SECRETS[process]

def secrets_for(trading_mode: str) -> tuple:
    """Return every secret any process needs in one trading mode, once each (what scripts/set_secrets.py asks for)

    Parameters:
        trading_mode (str): "paper" or "live"

    Returns:
        The names, Alpaca keys first
    """
    names = list(credentials.alpaca_key_names(trading_mode))
    for needed in PROCESS_SECRETS.values():
        names += [name for name in needed if name not in names]
    return tuple(names)

def missing_secret_problems(process: str, env: Environment) -> list:
    """Return one problem per secret the process needs that the store doesn't have, saying what happens without it

    Reading them at startup also masks every one found.

    Parameters:
        process (str): One of PROCESSES
        env (Environment): The loaded environment

    Returns:
        Readable problem strings for start_process, empty when every secret is there
    """
    alpaca = credentials.alpaca_key_names(env.trading_mode)
    alpaca_effect = ALPACA_EFFECTS[process].format(seconds=SECRET_RETRY_SECONDS)
    problems = []
    for name in process_secrets(process, env.trading_mode):
        if credentials.get(name) is not None:
            continue
        effect = alpaca_effect if name in alpaca else SECRET_EFFECTS[name]
        problems.append(f"{name} isn't in {credentials.where()}: {effect}. Set it with scripts/set_secrets.py --env "
                        f"{env.name}")
    return problems

def _pause(seconds: float, stopped, poll_seconds: float, sleep) -> bool:
    """Sleep seconds in pieces of poll_seconds; return False as soon as stopped() is true"""
    left = seconds
    while left > 0:
        if stopped():
            return False
        piece = min(left, poll_seconds)
        sleep(piece)
        left -= piece
    return not stopped()

def wait_for_secrets(names: tuple, *, process: str, stopped, notify=send, sleep=time.sleep,
                     retry_seconds: float = SECRET_RETRY_SECONDS,
                     poll_seconds: float = SHUTDOWN_POLL_SECONDS) -> list | None:
    """Wait until the store has every one of names (the Alpaca keys), checking again every retry_seconds

    The startup problems already alerted that they're missing; this logs the wait once and alerts once when they're
    found.

    Parameters:
        names (tuple): The secrets to wait for
        process (str): One of PROCESSES, for the messages
        stopped (callable): Returns True once a stop was asked for
        notify (callable): Sends (kind, message) like notifications.send
        sleep (callable): time.sleep or a fake
        retry_seconds (float): Seconds between checks
        poll_seconds (float): How often a stop request is looked at while waiting

    Returns:
        The values in the order of names, or None when a stop was asked for first
    """
    waited = False
    while True:
        values = [credentials.get(name) for name in names]
        if all(value is not None for value in values):
            if waited:
                message = f"{', '.join(names)} found in {credentials.where()}; the {process} starts now."
                health_log.info(message)
                notify("critical", message)
            return values
        if not waited:
            missing = [name for name, value in zip(names, values) if value is None]
            health_log.warning(f"The {process} waits for {missing}, checking every {retry_seconds} s")
            waited = True
        if not _pause(retry_seconds, stopped, poll_seconds, sleep):
            return None

@dataclass(frozen=True)
class Booted:
    """A started process, with the keys for its account; the entry point builds its clients from this"""
    env: Environment
    settings: AppSettings
    health_reader: object
    git_commit: str
    api_key: str = field(repr=False)
    secret_key: str = field(repr=False)

    @property
    def paper(self) -> bool:
        """True for the paper account, the paper= every client and stream takes"""
        return self.env.trading_mode == "paper"

def boot(process: str, argv: list, *, stop=None, extra_problems=(), enter=enter_environment, start=start_process,
         commit=read_git_commit, record_stop=stop_process) -> Booted | None:
    """Start a process: enter its environment (refusing on an identity problem), record the start with every problem
    found, then wait for its Alpaca keys

    The problems handed to start_process are the caller's (e.g. a strategy class that couldn't be built), then the
    settings file's, then one per missing secret.

    Parameters:
        process (str): One of PROCESSES
        argv (list): The command-line arguments after the program name
        stop (StopFlag | None): The bot's stop flag, checked while waiting; None (the fill stream) waits until found
        extra_problems (iterable): The caller's problems found before this
        enter (callable): enter_environment or a fake
        start (callable): start_process or a fake
        commit (callable): read_git_commit or a fake
        record_stop (callable): stop_process or a fake

    Returns:
        The Booted process, or None only when stop was given and asked for during the wait (bot_stopped recorded)
    """
    env = enter(process, argv)
    git_commit = commit()
    problems = [*extra_problems, *env.problems, *missing_secret_problems(process, env)]
    settings, health_reader = start(process, env, token=credentials.get("DISCORD_BOT_TOKEN"), git_commit=git_commit,
                                    extra_problems=problems)
    keys = wait_for_secrets(credentials.alpaca_key_names(env.trading_mode), process=process,
                            stopped=lambda: stop is not None and stop.requested)
    if keys is None:
        record_stop(Reporter(), process, stop.reason)
        return None
    api_key, secret_key = keys
    return Booted(env=env, settings=settings, health_reader=health_reader, git_commit=git_commit, api_key=api_key,
                  secret_key=secret_key)
