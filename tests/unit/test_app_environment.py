"""
test_app_environment.py
Unit tests for picking and loading the environment: its settings file, the identity checks that refuse to start,
the secrets each process needs, and the wait for the Alpaca keys
"""

#Standard Library
import re

#Third Party Libraries
import pytest

#Local Imports
import credentials
import notifications
from app import environment
from app.environment import (Environment, IdentityError, enter_environment, load_environment, pick_environment,
                             refusal_channel, refuse)
from config.constants import DISCORD_ROUTES
from logger import redact

DEV_SETTINGS = {"TRADING_MODE": "paper", "SECRETS_SOURCE": "keyring", "DB_SERVER": "localhost\\SQLEXPRESS",
                "DB_NAME": "noctis_dev", "DB_USER": "noctis_bot", "DB_TRUST_SERVER_CERT": "yes"}
PROD_SETTINGS = {**DEV_SETTINGS, "TRADING_MODE": "live", "DB_SERVER": "noctis.database.windows.net",
                 "DB_NAME": "noctis", "DB_TRUST_SERVER_CERT": "no"}
DEV = Environment(name="dev", trading_mode="paper", settings_file=".env.dev")

class FakeDiscord:
    """Stands in for requests.post: keeps each (URL, headers) posted to and answers 204"""

    def __init__(self):
        self.posts = []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.posts.append((url, headers))
        return type("Response", (), {"status_code": 204, "ok": True, "json": lambda self: {}})()

@pytest.fixture(autouse=True)
def fresh_notifier(monkeypatch):
    """Give each test the unconfigured notifier back afterwards, since a refusal configures it"""
    monkeypatch.setattr(notifications, "_notifier", notifications._notifier)

def posted(message) -> bool:
    """A refusal notify that reports its message posted"""
    return True

def recording(sent: list):
    """Return a refusal notify that keeps each message in sent and reports it posted"""
    def notify(message) -> bool:
        sent.append(message)
        return True

    return notify

def notifications_on(discord):
    """Return notifications.configure posting to the fake Discord without waiting"""
    def configure(*args, **kwargs):
        return notifications.configure(*args, http_post=discord, sleep=lambda seconds: None, **kwargs)

    return configure

def critical_url(discord_environment):
    """Return the URL the bot posts an environment's critical alerts to"""
    return f"https://discord.com/api/v10/channels/{DISCORD_ROUTES[discord_environment]['critical']}/messages"

def failing_load(message, trading_mode=None):
    """Stands in for load_environment: raises one IdentityError, with the trading mode it read when given"""
    def load(name):
        raise IdentityError(message, trading_mode=trading_mode)

    return load

class Configure:
    """Stands in for credentials.configure: keeps each (environment, source)"""

    def __init__(self):
        self.calls = []

    def __call__(self, environment, source):
        self.calls.append((environment, source))

def write_settings(root, file_name, settings):
    """Write a settings file the way .env files look: NAME=value per line"""
    (root / file_name).write_text("\n".join(f"{name}={value}" for name, value in settings.items()), encoding="utf-8")

def load(tmp_path, name="dev", file_name=".env.dev", settings=None, environ=None, configure=None):
    """Load an environment from a settings file in tmp_path; return (Environment, environ, configure)"""
    write_settings(tmp_path, file_name, DEV_SETTINGS if settings is None else settings)
    environ = {} if environ is None else environ
    configure = configure or Configure()
    return load_environment(name, root=tmp_path, environ=environ, configure=configure), environ, configure

def test_env_flag_picks_the_environment():
    """Take --env over NOCTIS_ENV"""
    assert pick_environment(["--env", "test"], {"NOCTIS_ENV": "prod"}) == "test"

def test_env_flag_with_equals_picks_the_environment():
    """Read --env=prod as well as --env prod"""
    assert pick_environment(["--env=prod"], {}) == "prod"

def test_os_environment_picks_it_without_a_flag():
    """Take NOCTIS_ENV when there's no --env flag"""
    assert pick_environment([], {"NOCTIS_ENV": "prod"}) == "prod"

def test_environment_defaults_to_dev():
    """Use dev when neither the flag nor NOCTIS_ENV is set"""
    assert pick_environment([], {}) == "dev"

def test_environment_name_is_trimmed_and_lowercased():
    """Read " PROD " as prod"""
    assert pick_environment(["--env", " PROD "], {}) == "prod"

def test_env_flag_without_a_value_is_an_empty_name():
    """Return an empty name for a bare --env, so loading refuses it instead of argparse exiting with code 2"""
    assert pick_environment(["--env"], {"NOCTIS_ENV": "prod"}) == ""

def test_dev_loads_its_settings_file_and_secret_store(tmp_path):
    """Load .env.dev into the environment variables and point credentials at dev's keyring service"""
    env, environ, configure = load(tmp_path)

    assert env == Environment(name="dev", trading_mode="paper", settings_file=".env.dev")
    assert environ["DB_NAME"] == "noctis_dev"
    assert configure.calls == [("dev", "keyring")]

def test_prod_loads_the_plain_env_file(tmp_path):
    """Load .env for prod, with any database server and either trading mode"""
    env, environ, _ = load(tmp_path, name="prod", file_name=".env", settings=PROD_SETTINGS)

    assert (env.name, env.trading_mode, environ["DB_SERVER"]) == ("prod", "live", "noctis.database.windows.net")

def test_test_environment_loads_its_own_file(tmp_path):
    """Load .env.test for the test environment"""
    env, _, configure = load(tmp_path, name="test", file_name=".env.test")

    assert (env.settings_file, configure.calls) == (".env.test", [("test", "keyring")])

def test_settings_file_value_replaces_one_already_set(tmp_path):
    """Use the settings file's value over one already in the environment variables"""
    _, environ, _ = load(tmp_path, environ={"DB_NAME": "noctis"})

    assert environ["DB_NAME"] == "noctis_dev"

def test_unknown_environment_refuses(tmp_path):
    """Refuse a name that isn't dev, test or prod"""
    with pytest.raises(IdentityError,
                       match=r"Unknown environment 'staging'. Expected one of \['dev', 'test', 'prod'\]"):
        load_environment("staging", root=tmp_path, environ={}, configure=Configure())

def test_missing_settings_file_refuses(tmp_path):
    """Refuse when the environment's settings file isn't there"""
    with pytest.raises(IdentityError, match=r"test's settings file \.env\.test isn't in"):
        load_environment("test", root=tmp_path, environ={}, configure=Configure())

@pytest.mark.parametrize("error", [PermissionError("access denied"),
                                   UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")])
def test_unreadable_settings_file_refuses(tmp_path, monkeypatch, error):
    """Refuse, naming the error, when the settings file is there but can't be read"""
    write_settings(tmp_path, ".env.dev", DEV_SETTINGS)

    def unreadable(path, **kwargs):
        raise error

    monkeypatch.setattr(environment, "dotenv_values", unreadable)

    with pytest.raises(IdentityError, match=f"dev's settings file .env.dev couldn't be read \\({type(error).__name__}"):
        load_environment("dev", root=tmp_path, environ={}, configure=Configure())

@pytest.mark.parametrize("mode", ["", "Lvie", "shadow"])
def test_trading_mode_that_is_not_paper_or_live_refuses(tmp_path, mode):
    """Refuse a missing or misspelled TRADING_MODE, naming no trading mode, so a prod refusal goes to live"""
    with pytest.raises(IdentityError, match=f"TRADING_MODE {mode!r} in .env.dev isn't one of") as refusal:
        load(tmp_path, settings={**DEV_SETTINGS, "TRADING_MODE": mode})

    assert refusal.value.trading_mode is None

@pytest.mark.parametrize("name, trading_mode", [("dev", "live"), ("test", "live"), ("test", None)])
def test_dev_and_test_refusals_go_to_dev_whatever_the_mode(name, trading_mode):
    """Send dev's and test's refusals to dev, never to the paper or live channel, whatever mode they named"""
    assert refusal_channel(name, IdentityError("refused", trading_mode=trading_mode)) == "dev"

def test_trading_mode_is_trimmed_and_lowercased(tmp_path):
    """Read " Paper " as paper"""
    env, _, _ = load(tmp_path, settings={**DEV_SETTINGS, "TRADING_MODE": " Paper "})

    assert env.trading_mode == "paper"

@pytest.mark.parametrize("source", ["", "vault"])
def test_unknown_secrets_source_refuses(tmp_path, source):
    """Refuse a missing or unknown SECRETS_SOURCE before configuring credentials"""
    configure = Configure()

    with pytest.raises(IdentityError, match=f"SECRETS_SOURCE {source!r} in .env.dev isn't one of"):
        load(tmp_path, settings={**DEV_SETTINGS, "SECRETS_SOURCE": source}, configure=configure)
    assert configure.calls == []

@pytest.mark.parametrize("name, file_name", [("dev", ".env.dev"), ("test", ".env.test")])
def test_dev_and_test_refuse_the_live_account(tmp_path, name, file_name):
    """Refuse TRADING_MODE live outside prod"""
    with pytest.raises(IdentityError, match=f"{name} runs only on paper; TRADING_MODE is 'live'"):
        load(tmp_path, name=name, file_name=file_name, settings={**DEV_SETTINGS, "TRADING_MODE": "live"})

@pytest.mark.parametrize("server", ["noctis.database.windows.net", "localhost\\SQLEXPRESS2", ""])
def test_dev_refuses_a_database_server_that_is_not_a_dev_server(tmp_path, server):
    """Refuse a DB_SERVER that isn't in DEV_DB_SERVERS (a missing one included)"""
    with pytest.raises(IdentityError, match=f"dev runs only against DEV_DB_SERVERS .*; DB_SERVER is "
                                            f"{re.escape(repr(server))}"):
        load(tmp_path, settings={**DEV_SETTINGS, "DB_SERVER": server})

def test_dev_server_is_matched_trimmed_and_in_any_case(tmp_path):
    """Accept " LOCALHOST\\sqlexpress " as localhost\\SQLEXPRESS"""
    env, _, _ = load(tmp_path, settings={**DEV_SETTINGS, "DB_SERVER": " LOCALHOST\\sqlexpress "})

    assert env.name == "dev"

def test_guard_refusal_comes_after_the_secret_store_is_set(tmp_path):
    """Configure credentials before the dev guard, so its refusal alert can read the bot token"""
    configure = Configure()

    with pytest.raises(IdentityError):
        load(tmp_path, settings={**DEV_SETTINGS, "TRADING_MODE": "live"}, configure=configure)
    assert configure.calls == [("dev", "keyring")]

def test_secret_left_in_the_settings_file_is_a_problem_and_not_loaded(tmp_path):
    """Report a secret still in the settings file, keep it out of the environment variables and mask its value"""
    env, environ, _ = load(tmp_path, settings={**DEV_SETTINGS, "FMP_API_KEY": "fake-fmp-key"})

    assert env.problems == ("FMP_API_KEY is in .env.dev, where it isn't read (secrets come from the secret store); "
                            "remove it",)
    assert "FMP_API_KEY" not in environ
    assert redact("fake-fmp-key") == "********"

def test_missing_database_setting_is_a_problem(tmp_path):
    """Report a missing or blank database setting; the bot runs on and the database steps retry"""
    settings = {name: value for name, value in PROD_SETTINGS.items() if name != "DB_NAME"}

    env, _, _ = load(tmp_path, name="prod", file_name=".env", settings={**settings, "DB_USER": " "})

    assert env.problems == ("DB_NAME is missing or blank in the settings file; the database can't be reached until "
                            "it's set",
                            "DB_USER is missing or blank in the settings file; the database can't be reached until "
                            "it's set")

def test_bad_trust_server_cert_is_a_startup_problem(tmp_path):
    """Report a DB_TRUST_SERVER_CERT that isn't yes or no at startup, the same rule get_connection applies"""
    settings = {**PROD_SETTINGS, "DB_TRUST_SERVER_CERT": "true"}

    env, _, _ = load(tmp_path, name="prod", file_name=".env", settings=settings)

    assert env.problems == ("DB_TRUST_SERVER_CERT 'true' isn't one of ['yes', 'no']; the database can't be reached "
                            "until it's fixed",)

def test_dev_and_test_post_to_the_dev_discord_environment():
    """Send dev and test messages to Discord's dev channels"""
    test = Environment(name="test", trading_mode="paper", settings_file=".env.test")

    assert (DEV.discord, test.discord) == ("dev", "dev")

def test_prod_posts_to_its_trading_modes_discord_environment():
    """Send prod messages to the paper or live channels by TRADING_MODE"""
    paper = Environment(name="prod", trading_mode="paper", settings_file=".env")
    live = Environment(name="prod", trading_mode="live", settings_file=".env")

    assert (paper.discord, live.discord) == ("paper", "live")

def test_label_names_the_environment_and_trading_mode():
    """Read "dev (paper)" in startup rows and messages"""
    assert DEV.label == "dev (paper)"

def test_refusal_logs_alerts_and_exits_with_the_no_restart_code(caplog):
    """Log the refusal, send one critical alert and exit with code 78 (systemd won't restart it)"""
    sent, codes = [], []

    refuse("bot", IdentityError("dev runs only on paper"), notify=recording(sent), exit=codes.append)

    assert sent == ["Noctis bot refused to start: dev runs only on paper. Nothing was written to the database; fix "
                    "the setting and start it again."]
    assert codes == [78]
    assert [record.levelname for record in caplog.records if "refused to start" in record.message] == ["CRITICAL"]

def test_enter_environment_refuses_an_identity_problem():
    """Refuse (alert, exit 78) when the picked environment can't be loaded"""
    sent, codes = [], []

    enter_environment("fill_stream", ["--env", "staging"], environ={}, notify=recording(sent), exit=codes.append)

    assert codes == [78]
    assert sent[0].startswith("Noctis fill_stream refused to start: Unknown environment 'staging'")

def test_enter_environment_returns_the_loaded_environment(tmp_path, monkeypatch):
    """Return the environment the flag picked, loaded, and remember that this process entered it"""
    monkeypatch.setattr(environment, "_current", None)
    write_settings(tmp_path, ".env.dev", DEV_SETTINGS)
    before = environment.entered()

    env = enter_environment("bot", [], environ={},
                            load=lambda name: load_environment(name, root=tmp_path, environ={}, configure=Configure()))

    assert (env.name, before, environment.entered()) == ("dev", False, True)

def test_refused_environment_is_never_entered(monkeypatch):
    """Leave the process not entered when its environment is refused"""
    monkeypatch.setattr(environment, "_current", None)

    enter_environment("fill_stream", ["--env", "staging"], environ={}, notify=posted,
                      exit=lambda code: None)

    assert environment.entered() is False

def test_settings_left_out_of_the_file_are_not_taken_from_the_shell(tmp_path):
    """Refuse a TRADING_MODE the settings file doesn't set, even when the shell has one (identity comes from the
    file only)"""
    settings = {name: value for name, value in DEV_SETTINGS.items() if name != "TRADING_MODE"}

    with pytest.raises(IdentityError, match="TRADING_MODE '' in .env.dev isn't one of"):
        load(tmp_path, settings=settings, environ={"TRADING_MODE": "paper"})

def test_secrets_source_left_out_of_the_file_is_not_taken_from_the_shell(tmp_path):
    """Refuse a SECRETS_SOURCE the settings file doesn't set, even when the shell has one"""
    settings = {name: value for name, value in DEV_SETTINGS.items() if name != "SECRETS_SOURCE"}

    with pytest.raises(IdentityError, match="SECRETS_SOURCE '' in .env.dev isn't one of"):
        load(tmp_path, settings=settings, environ={"SECRETS_SOURCE": DEV_SETTINGS["SECRETS_SOURCE"]})

def test_dev_guard_ignores_a_database_server_only_in_the_shell(tmp_path):
    """Refuse dev when DB_SERVER is set only in the shell, not in .env.dev"""
    settings = {name: value for name, value in DEV_SETTINGS.items() if name != "DB_SERVER"}

    with pytest.raises(IdentityError, match="DB_SERVER is ''"):
        load(tmp_path, settings=settings, environ={"DB_SERVER": DEV_SETTINGS["DB_SERVER"]})

def test_database_setting_only_in_the_shell_is_dropped_and_reported(tmp_path):
    """Drop a database setting the settings file doesn't set, and report it missing, so the shell can't pick the
    database"""
    settings = {name: value for name, value in PROD_SETTINGS.items() if name != "DB_NAME"}

    env, environ, _ = load(tmp_path, name="prod", file_name=".env", settings=settings, environ={"DB_NAME": "noctis"})

    assert "DB_NAME" not in environ
    assert env.problems == ("DB_NAME is missing or blank in the settings file; the database can't be reached until "
                            "it's set",)

def test_test_environment_refuses_a_server_that_is_not_a_dev_server(tmp_path):
    """Apply the database server guard to test as well as dev"""
    with pytest.raises(IdentityError, match="test runs only against DEV_DB_SERVERS"):
        load(tmp_path, name="test", file_name=".env.test",
             settings={**DEV_SETTINGS, "DB_SERVER": "noctis.database.windows.net"})

def test_prod_accepts_a_local_database_server(tmp_path):
    """Leave prod's database server unchecked (the guard is for dev and test only)"""
    env, _, _ = load(tmp_path, name="prod", file_name=".env", settings={**PROD_SETTINGS, "DB_SERVER": "localhost"})

    assert env.name == "prod"

@pytest.mark.parametrize("secret", credentials.SECRET_NAMES)
def test_every_secret_name_left_in_the_file_is_reported(tmp_path, secret):
    """Report and keep out every secret name, not just one, when it's left in the settings file"""
    env, environ, _ = load(tmp_path, settings={**DEV_SETTINGS, secret: "fake-leftover-value"})

    assert env.problems[0].startswith(f"{secret} is in .env.dev, where it isn't read")
    assert secret not in environ

def test_settings_file_does_not_fill_in_shell_values(tmp_path, monkeypatch):
    """Read ${NAME} in the settings file as plain text, so a line can't pull a database server from the shell"""
    monkeypatch.setenv("NOCTIS_SHELL_SERVER", DEV_SETTINGS["DB_SERVER"])

    with pytest.raises(IdentityError, match=re.escape("DB_SERVER is '${NOCTIS_SHELL_SERVER}'")):
        load(tmp_path, settings={**DEV_SETTINGS, "DB_SERVER": "${NOCTIS_SHELL_SERVER}"})

@pytest.mark.parametrize("retired", ["DISCORD_TRADES_HOOK", "DISCORD_ROUTINE_HOOK", "DISCORD_CRITICAL_HOOK"])
def test_retired_webhook_left_in_the_settings_file_is_a_problem_and_not_loaded(tmp_path, retired):
    """Report a webhook the bot no longer uses, keep it out of the environment variables and mask its value"""
    hook = "https://discord.com/api/webhooks/2/fake-retired-token"

    env, environ, _ = load(tmp_path, settings={**DEV_SETTINGS, retired: hook})

    assert env.problems == (f"{retired} is in .env.dev but isn't used any more; remove it",)
    assert retired not in environ
    assert redact(hook) == "********"

def test_refusal_before_the_store_is_set_sets_it_up_for_the_alert():
    """Point credentials at the named environment's default store before alerting a refusal that came first"""
    calls, codes = [], []

    enter_environment("bot", ["--env", "test"], environ={}, load=failing_load("test's settings file is missing"),
                      configure=lambda name, source: calls.append((name, source)), notify=posted,
                      exit=codes.append)

    assert (calls, codes) == ([("test", DEV_SETTINGS["SECRETS_SOURCE"])], [78])

def test_refusal_of_an_unknown_environment_sets_up_no_store():
    """Leave credentials alone for an unknown environment name (there's no service to read)"""
    calls = []

    enter_environment("bot", ["--env", "staging"], environ={}, configure=lambda name, source: calls.append(name),
                      notify=posted, exit=lambda code: None)

    assert calls == []

def test_refusal_after_the_store_is_set_keeps_it(use_secrets):
    """Leave an already configured store as it is (the dev / test guard refused after configuring it)"""
    use_secrets({})
    calls = []

    enter_environment("bot", ["--env", "dev"], environ={}, load=failing_load("dev runs only on paper"),
                      configure=lambda name, source: calls.append(name), notify=posted,
                      exit=lambda code: None)

    assert calls == []

def test_refusal_still_exits_when_setting_up_the_store_fails(caplog):
    """Exit 78 and log why when the store for the alert can't be set up"""
    codes = []

    def broken(name, source):
        raise RuntimeError("no backend")

    enter_environment("bot", ["--env", "dev"], environ={}, load=failing_load("TRADING_MODE '' isn't one of"),
                      configure=broken, notify=posted, exit=codes.append)

    assert codes == [78]
    assert "RuntimeError: no backend" in caplog.text

def test_refusal_alert_goes_to_the_critical_channel_through_the_bot(fake_store):
    """Post the refusal once to the environment's critical channel with the bot token its store holds, before exiting
    78 (the real credentials.configure, reading a fake store)"""
    fake_store({"DISCORD_BOT_TOKEN": "fake-bot-token"})
    discord, codes = FakeDiscord(), []

    enter_environment("bot", ["--env", "dev"], environ={}, load=failing_load("SECRETS_SOURCE 'vault' isn't one of"),
                      configure_notifications=notifications_on(discord), exit=codes.append)

    assert (discord.posts, codes) == ([(critical_url("dev"), {"Authorization": "Bot fake-bot-token"})], [78])

@pytest.mark.parametrize("trading_mode, channel", [("paper", "paper"), ("live", "live"), (None, "live")])
def test_prod_refusal_goes_to_its_trading_modes_channel(fake_store, trading_mode, channel):
    """Send prod's refusal to the trading mode its settings file named, or to live when it named none it could read"""
    fake_store({"DISCORD_BOT_TOKEN": "fake-bot-token"}, environment="prod")
    discord = FakeDiscord()

    enter_environment("bot", ["--env", "prod"], environ={},
                      load=failing_load("SECRETS_SOURCE 'vault' isn't one of", trading_mode=trading_mode),
                      configure_notifications=notifications_on(discord), exit=lambda code: None)

    assert [url for url, _ in discord.posts] == [critical_url(channel)]

def test_refusal_while_discord_is_down_writes_no_file(fake_store, tmp_path):
    """Save nothing when the refusal's alert can't be posted (503): a refusal writes nothing, and still exits 78"""
    fake_store({"DISCORD_BOT_TOKEN": "fake-bot-token"})
    codes = []
    down = lambda url, json=None, headers=None, timeout=None: type("Response", (), {"status_code": 503, "ok": False})()

    def configure(*args, **kwargs):
        return notifications.configure(*args, http_post=down, sleep=lambda seconds: None, log_dir=tmp_path, **kwargs)

    enter_environment("bot", ["--env", "dev"], environ={}, load=failing_load("dev runs only on paper"),
                      configure_notifications=configure, exit=codes.append)

    assert (codes, list(tmp_path.iterdir())) == ([78], [])

def test_refusal_alert_that_isnt_delivered_says_so_in_the_log(caplog):
    """Log an error when the refusal's alert couldn't be posted, so the log says it's the only record"""
    error = IdentityError("dev runs only on paper")

    environment.refuse("bot", error, notify=lambda message: False, exit=lambda code: None)

    assert "The refusal alert wasn't posted to Discord; this log is its only record" in caplog.text

def test_refusal_without_a_bot_token_is_only_logged(fake_store, caplog):
    """Log the refusal and post nothing when the store has no bot token, and still exit 78"""
    fake_store({})
    discord, codes = FakeDiscord(), []

    enter_environment("bot", ["--env", "dev"], environ={}, load=failing_load("dev runs only on paper"),
                      configure_notifications=notifications_on(discord), exit=codes.append)

    assert (discord.posts, codes) == ([], [78])
    assert "refused to start: dev runs only on paper" in caplog.text

def test_refusal_sets_up_notifications_that_save_nothing(fake_store):
    """Set up the refusal's notifications for its environment with the store's token and no failed-message file,
    since a refusal writes nothing"""
    fake_store({"DISCORD_BOT_TOKEN": "fake-bot-token"})
    calls = []

    enter_environment("fill_stream", ["--env", "dev"], environ={}, load=failing_load("dev runs only on paper"),
                      configure_notifications=lambda *args, **kwargs: calls.append((args, kwargs)),
                      notify=posted, exit=lambda code: None)

    assert calls == [(("dev", "fake-bot-token", DISCORD_ROUTES), {"process": "fill_stream", "save_failed": False})]

def test_refusal_of_an_unknown_environment_sets_up_no_notifications():
    """Leave notifications alone for an unknown environment name (there's no channel to post to)"""
    calls = []

    enter_environment("bot", ["--env", "staging"], environ={}, configure=lambda name, source: None,
                      configure_notifications=lambda *args, **kwargs: calls.append(args), exit=lambda code: None)

    assert calls == []

def test_refusal_still_exits_when_setting_up_notifications_fails(caplog):
    """Exit 78 and log why when notifications can't be set up for the refusal alert"""
    codes = []

    def broken(*args, **kwargs):
        raise RuntimeError("bad routes")

    enter_environment("bot", ["--env", "dev"], environ={}, load=failing_load("dev runs only on paper"),
                      configure=lambda name, source: None, configure_notifications=broken, exit=codes.append)

    assert codes == [78]
    assert "RuntimeError: bad routes" in caplog.text

def test_identity_error_raised_after_the_trading_mode_was_read_carries_it(tmp_path):
    """Keep the trading mode the settings file named on a later refusal, so the alert finds its channel"""
    with pytest.raises(IdentityError) as raised:
        load(tmp_path, name="prod", file_name=".env", settings={**PROD_SETTINGS, "SECRETS_SOURCE": "vault"})

    assert raised.value.trading_mode == "live"

