"""
test_app_boot.py
Unit tests for starting a process the same way for the bot and the fill stream: which secrets each needs, the startup
problems they give, the wait for the Alpaca keys, and boot's result for the right account
"""

#Local Imports
import credentials
from app import Booted, Environment, boot, missing_secret_problems, process_secrets, secrets_for, wait_for_secrets
from app.boot import PROCESS_SECRETS
from app.loop import StopFlag
from app.startup import Reporter

DEV = Environment(name="dev", trading_mode="paper", settings_file=".env.dev",
                  problems=("FMP_API_KEY is in .env.dev, where it isn't read",))
PROD_LIVE = Environment(name="prod", trading_mode="live", settings_file=".env")
WHERE = "the keyring (service 'noctis-dev')"
PAPER_KEYS = {"ALPACA_API_KEY_PAPER": "fake-paper-key", "ALPACA_SECRET_KEY_PAPER": "fake-paper-secret"}
LIVE_KEYS = {"ALPACA_API_KEY_LIVE": "fake-live-key", "ALPACA_SECRET_KEY_LIVE": "fake-live-secret"}
OTHER_SECRETS = {"DB_PASSWORD": "fake-db-password", "DISCORD_BOT_TOKEN": "fake-bot-token",
                 "DISCORD_CRITICAL_HOOK": "https://discord.com/api/webhooks/1/fake-webhook-token",
                 "FMP_API_KEY": "fake-fmp-key"}

class Start:
    """Stands in for start_process: keeps what it got and returns (settings, health reader)"""

    def __init__(self):
        self.calls = []

    def __call__(self, process, env, *, token, git_commit, extra_problems):
        self.calls.append({"process": process, "env": env, "token": token, "git_commit": git_commit,
                           "extra_problems": extra_problems})
        return "settings", "reader"

class StopRecorder:
    """Stands in for stop_process: keeps (reporter type, process, reason)"""

    def __init__(self):
        self.calls = []

    def __call__(self, reporter, process, reason):
        self.calls.append((type(reporter), process, reason))

def run_boot(process="bot", env=DEV, *, stop=None, extra_problems=(), start=None, record_stop=None):
    """Run boot with the environment, start_process, the commit and the stop record faked"""
    return boot(process, [], stop=stop, extra_problems=extra_problems, enter=lambda process, argv: env,
                start=start or Start(), commit=lambda: "c" * 40, record_stop=record_stop or StopRecorder())

def test_each_process_needs_its_modes_alpaca_keys_and_its_own_secrets():
    """List the mode's Alpaca keys first, then the process's own secrets (the fill stream has no screener)"""
    assert process_secrets("bot", "paper") == ("ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER", "DB_PASSWORD",
                                               "DISCORD_BOT_TOKEN", "DISCORD_CRITICAL_HOOK", "FMP_API_KEY")
    assert process_secrets("fill_stream", "live") == ("ALPACA_API_KEY_LIVE", "ALPACA_SECRET_KEY_LIVE", "DB_PASSWORD",
                                                      "DISCORD_BOT_TOKEN", "DISCORD_CRITICAL_HOOK")

def test_secrets_for_a_mode_are_every_secret_any_process_needs_in_it():
    """List what scripts/set_secrets.py asks for: the mode's keys and every process's secrets, once each"""
    assert secrets_for("paper") == ("ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER", "DB_PASSWORD",
                                    "DISCORD_BOT_TOKEN", "DISCORD_CRITICAL_HOOK", "FMP_API_KEY")

def test_every_secret_name_is_needed_by_some_process():
    """Keep SECRET_NAMES and the processes' needs the same, so no secret is listed but never read"""
    needed = set(credentials.alpaca_key_names("paper") + credentials.alpaca_key_names("live"))
    needed |= {name for names in PROCESS_SECRETS.values() for name in names}

    assert needed == set(credentials.SECRET_NAMES)

def test_every_missing_secret_is_a_problem_with_what_happens_and_how_to_set_it(use_secrets):
    """Give one problem per missing secret the bot needs, in order, saying what happens and how to set it"""
    use_secrets({})

    problems = missing_secret_problems("bot", DEV)

    assert [problem.split(" ")[0] for problem in problems] == list(process_secrets("bot", "paper"))
    assert problems[2] == (f"DB_PASSWORD isn't in {WHERE}: the database can't be reached; every database step "
                           "retries each tick until it's set. Set it with scripts/set_secrets.py --env dev")

def test_no_problems_when_the_store_has_every_secret(use_secrets):
    """Report nothing when every secret the bot needs is there"""
    use_secrets({**PAPER_KEYS, **OTHER_SECRETS})

    assert missing_secret_problems("bot", DEV) == []

def test_live_run_checks_the_live_keys(use_secrets):
    """Check the live Alpaca keys, not the paper ones, for a live run"""
    use_secrets({**PAPER_KEYS, **OTHER_SECRETS}, environment="prod")

    problems = missing_secret_problems("bot", PROD_LIVE)

    assert [problem.split(" ")[0] for problem in problems] == ["ALPACA_API_KEY_LIVE", "ALPACA_SECRET_KEY_LIVE"]

def test_missing_alpaca_key_says_no_exits_run_while_the_bot_waits(use_secrets):
    """Say that exits wait with the buys, and that Alpaca's stop and target orders still protect open positions"""
    use_secrets(OTHER_SECRETS)

    problems = missing_secret_problems("bot", DEV)

    assert problems[0] == (f"ALPACA_API_KEY_PAPER isn't in {WHERE}: the bot waits for the Alpaca keys, checking every "
                           "60 s; until they're set nothing trades and no exits run (Alpaca's stop and target orders "
                           "still protect open positions). Set it with scripts/set_secrets.py --env dev")

def test_missing_alpaca_key_for_the_fill_stream_says_fills_are_caught_up(use_secrets):
    """Say the fill stream records fills once the keys are set, the catch-up finding the ones it missed"""
    use_secrets(OTHER_SECRETS)

    problems = missing_secret_problems("fill_stream", DEV)

    assert problems[0].startswith(f"ALPACA_API_KEY_PAPER isn't in {WHERE}: the fill_stream waits for the Alpaca keys, "
                                  "checking every 60 s; fills are recorded once they're set (the catch-up finds the "
                                  "ones it missed)")

def test_each_other_missing_secret_says_what_happens_without_it(use_secrets):
    """Say for the token, the webhook and the screener key what the bot does without them"""
    use_secrets({**PAPER_KEYS, "DB_PASSWORD": "fake-db-password"})

    problems = missing_secret_problems("bot", DEV)

    effects = [problem.split(": ", 1)[1].split(". Set it")[0] for problem in problems]
    assert effects == ["Discord messages go out only through the critical webhook (critical) or the log (the rest); "
                       "the token is read at startup, so restart the process once it's set",
                       "critical alerts have no fallback when the bot token fails",
                       "the screener can't run; strategies see the popular fill and the tickers they hold, and the "
                       "screen is tried again every SCREEN_RETRY_MINUTES"]

def test_keys_found_at_once_are_returned_without_waiting(use_secrets):
    """Return the values in order with no sleep and no alert when the store has them"""
    use_secrets(PAPER_KEYS)
    sent, sleeps = [], []

    values = wait_for_secrets(("ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER"), process="bot",
                              stopped=lambda: False, notify=lambda kind, message: sent.append(message),
                              sleep=sleeps.append)

    assert (values, sent, sleeps) == (["fake-paper-key", "fake-paper-secret"], [], [])

def test_missing_keys_are_checked_again_until_found_and_alerted_once(use_secrets, caplog):
    """Check again every retry_seconds (sleeping in poll pieces), log the wait once, then alert once when found"""
    backend = use_secrets({})
    sent, sleeps = [], []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 4:
            backend.values.update({("noctis-dev", name): value for name, value in PAPER_KEYS.items()})

    values = wait_for_secrets(("ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER"), process="bot",
                              stopped=lambda: False, notify=lambda kind, message: sent.append((kind, message)),
                              sleep=sleep, retry_seconds=3, poll_seconds=2)

    assert values == ["fake-paper-key", "fake-paper-secret"]
    assert sleeps == [2, 1, 2, 1]
    assert sent == [("critical", f"ALPACA_API_KEY_PAPER, ALPACA_SECRET_KEY_PAPER found in {WHERE}; the bot starts "
                                 "now.")]
    assert caplog.text.count("waits for") == 1

def test_wait_alerts_only_once_both_keys_are_found(use_secrets, caplog):
    """Alert once, only when the second key turns up after the first, and name only the missing one in the log"""
    backend = use_secrets({"ALPACA_API_KEY_PAPER": "fake-paper-key"})
    sent = []

    def sleep(seconds):
        backend.values[("noctis-dev", "ALPACA_SECRET_KEY_PAPER")] = "fake-paper-secret"

    values = wait_for_secrets(("ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER"), process="bot",
                              stopped=lambda: False, notify=lambda kind, message: sent.append(message), sleep=sleep,
                              retry_seconds=1, poll_seconds=1)

    assert values == ["fake-paper-key", "fake-paper-secret"]
    assert len(sent) == 1
    assert caplog.text.count("waits for ['ALPACA_SECRET_KEY_PAPER']") == 1

def test_stop_while_waiting_returns_none_without_an_alert(use_secrets):
    """Return None as soon as a stop is asked for, without the found alert"""
    use_secrets({})
    sent, sleeps = [], []

    values = wait_for_secrets(("ALPACA_API_KEY_PAPER",), process="bot", stopped=lambda: len(sleeps) >= 2,
                              notify=lambda kind, message: sent.append(message), sleep=sleeps.append,
                              retry_seconds=60, poll_seconds=1)

    assert (values, sent, sleeps) == (None, [], [1, 1])

def test_keys_already_there_are_returned_even_when_a_stop_was_asked_for(use_secrets):
    """Return the values when the keys are there, whatever the stop flag says (run_bot handles the stop)"""
    use_secrets(PAPER_KEYS)

    values = wait_for_secrets(("ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER"), process="bot",
                              stopped=lambda: True, notify=lambda kind, message: None, sleep=lambda seconds: None)

    assert values == ["fake-paper-key", "fake-paper-secret"]

def test_boot_returns_the_paper_account_settings_and_commit(use_secrets):
    """Return the environment, settings, health reader, commit and paper keys once they're found"""
    use_secrets({**PAPER_KEYS, **OTHER_SECRETS})

    booted = run_boot()

    assert booted == Booted(env=DEV, settings="settings", health_reader="reader", git_commit="c" * 40,
                            api_key="fake-paper-key", secret_key="fake-paper-secret")
    assert booted.paper is True

def test_booted_repr_never_shows_the_alpaca_keys():
    """Leave the keys out of Booted's printed form (a print, a debugger, a failed test's output)"""
    booted = Booted(env=DEV, settings="settings", health_reader="reader", git_commit="c" * 40,
                    api_key="fake-paper-key", secret_key="fake-paper-secret")

    shown = repr(booted)

    assert "fake-paper-key" not in shown and "fake-paper-secret" not in shown

def test_boot_hands_start_the_environment_every_problem_and_the_token(use_secrets):
    """Give start_process the caller's problems, the settings file's, then the missing secrets', and the token"""
    use_secrets({**PAPER_KEYS, "DISCORD_BOT_TOKEN": "fake-bot-token", "DISCORD_CRITICAL_HOOK": "https://x.com/a/b",
                 "FMP_API_KEY": "fake-fmp-key"})
    start = Start()

    run_boot(extra_problems=["Strategy class Broken couldn't be built"], start=start)

    call = start.calls[0]
    assert (call["process"], call["env"], call["token"], call["git_commit"]) == ("bot", DEV, "fake-bot-token", "c" * 40)
    assert call["extra_problems"][:2] == ["Strategy class Broken couldn't be built",
                                          "FMP_API_KEY is in .env.dev, where it isn't read"]
    assert call["extra_problems"][2].startswith("DB_PASSWORD isn't in")
    assert len(call["extra_problems"]) == 3

def test_live_boot_returns_the_live_keys(use_secrets):
    """Wait for and return the live keys, not paper's, for a live run"""
    use_secrets({**PAPER_KEYS, **LIVE_KEYS, **OTHER_SECRETS}, environment="prod")

    booted = run_boot(env=PROD_LIVE)

    assert (booted.api_key, booted.secret_key, booted.paper) == ("fake-live-key", "fake-live-secret", False)

def test_stop_during_the_wait_records_it_and_returns_none(use_secrets):
    """Record bot_stopped through a Reporter (no Services yet) and return None when a stop came while waiting"""
    use_secrets(OTHER_SECRETS)
    stop, record_stop = StopFlag(), StopRecorder()
    stop.request("SIGINT")

    booted = run_boot(stop=stop, record_stop=record_stop)

    assert (booted, record_stop.calls) == (None, [(Reporter, "bot", "SIGINT")])
