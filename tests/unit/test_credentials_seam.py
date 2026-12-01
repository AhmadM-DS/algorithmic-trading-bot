"""
test_credentials_seam.py
Unit tests for the secrets seam: which store it reads, what it caches, what a missing or unreachable secret does, and
what it masks
"""

#Third Party Libraries
from keyring.errors import KeyringLocked
import pytest

#Local Imports
import credentials
from credentials import MissingSecret, SECRET_NAMES, alpaca_key_names
from logger import redact

HOOK = "https://discord.com/api/webhooks/123/fake-webhook-token"

def test_secret_names_cover_every_secret_the_bot_reads():
    """List the Alpaca keys for both modes, the database password, Discord's token and webhook, and the FMP key"""
    assert set(SECRET_NAMES) == {"ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER", "ALPACA_API_KEY_LIVE",
                                 "ALPACA_SECRET_KEY_LIVE", "DB_PASSWORD", "DISCORD_BOT_TOKEN",
                                 "DISCORD_CRITICAL_HOOK", "FMP_API_KEY"}

def test_secret_is_read_from_the_environments_service(use_secrets):
    """Read a secret from service noctis-<environment>, username = the secret's name"""
    backend = use_secrets({"FMP_API_KEY": "fake-fmp-key"}, environment="test")

    value = credentials.get("FMP_API_KEY")

    assert (value, backend.reads) == ("fake-fmp-key", [("noctis-test", "FMP_API_KEY")])

def test_found_secret_is_read_from_the_store_once(use_secrets):
    """Keep a found value, so later asks don't read the store again"""
    backend = use_secrets({"FMP_API_KEY": "fake-fmp-key"})

    credentials.get("FMP_API_KEY")
    value = credentials.get("FMP_API_KEY")

    assert (value, len(backend.reads)) == ("fake-fmp-key", 1)

def test_missing_secret_is_none_and_asked_again_next_time(use_secrets):
    """Return None for a secret the store doesn't hold, and read the store again on the next ask"""
    backend = use_secrets({})

    values = (credentials.get("FMP_API_KEY"), credentials.get("FMP_API_KEY"))

    assert (values, len(backend.reads)) == ((None, None), 2)

def test_missing_secret_is_logged_once_until_it_is_found(caplog, use_secrets):
    """Log a missing secret once however often it's asked for, and once more when it turns up"""
    backend = use_secrets({})

    credentials.get("FMP_API_KEY")
    credentials.get("FMP_API_KEY")
    backend.values[("noctis-dev", "FMP_API_KEY")] = "fake-fmp-key"
    credentials.get("FMP_API_KEY")

    assert caplog.text.count("FMP_API_KEY isn't in") == 1
    assert caplog.text.count("FMP_API_KEY found in") == 1

def test_blank_secret_counts_as_missing(use_secrets):
    """Treat an empty or blank stored value as missing"""
    use_secrets({"FMP_API_KEY": "  "})

    assert credentials.get("FMP_API_KEY") is None

def test_unreachable_store_counts_as_missing(caplog, use_secrets):
    """Return None when the store raises a keyring error, log why, and ask again next time"""
    backend = use_secrets({"FMP_API_KEY": "fake-fmp-key"}, errors=[KeyringLocked("locked")])

    first = credentials.get("FMP_API_KEY")
    second = credentials.get("FMP_API_KEY")

    assert (first, second) == (None, "fake-fmp-key")
    assert "KeyringLocked" in caplog.text
    assert len(backend.reads) == 2

def test_unexpected_store_error_counts_as_missing_and_logs_its_traceback(caplog, use_secrets):
    """Return None for any other error from the store (e.g. a Windows credential error), logged once with its
    traceback, so a store bug never crashes startup or drops an alert"""
    backend = use_secrets({"FMP_API_KEY": "fake-fmp-key"}, errors=[RuntimeError("bug in the store"),
                                                                   RuntimeError("bug in the store")])

    values = (credentials.get("FMP_API_KEY"), credentials.get("FMP_API_KEY"), credentials.get("FMP_API_KEY"))

    assert (values, len(backend.reads)) == ((None, None, "fake-fmp-key"), 3)
    assert caplog.text.count("Traceback") == 1
    assert "RuntimeError: bug in the store" in caplog.text

def test_require_raises_when_the_store_cannot_be_read(use_secrets):
    """Raise MissingSecret when the store raises, as for a missing entry"""
    use_secrets({"DB_PASSWORD": "fake-db-password"}, errors=[KeyringLocked("locked")])

    with pytest.raises(MissingSecret, match="DB_PASSWORD isn't in the keyring"):
        credentials.require("DB_PASSWORD")

def test_require_before_configure_raises():
    """Raise MissingSecret saying credentials isn't configured when no store is set"""
    with pytest.raises(MissingSecret, match=r"DB_PASSWORD isn't in no secret store \(credentials.configure"):
        credentials.require("DB_PASSWORD")

def test_unconfigured_seam_has_no_secrets():
    """Return None for every secret before configure is called"""
    assert credentials.get("DB_PASSWORD") is None

def test_seam_never_reads_the_process_environment(monkeypatch, use_secrets):
    """Ignore a secret set as an environment variable"""
    monkeypatch.setenv("FMP_API_KEY", "fake-fmp-key")
    use_secrets({})

    assert credentials.get("FMP_API_KEY") is None

def test_unknown_secret_name_is_refused(use_secrets):
    """Raise for a name that isn't in SECRET_NAMES, so a typo shows up at once"""
    use_secrets({})

    with pytest.raises(ValueError, match="Unknown secret 'FMP_KEY'"):
        credentials.get("FMP_KEY")

def test_require_returns_a_found_secret(use_secrets):
    """Return the value when the store holds it"""
    use_secrets({"DB_PASSWORD": "fake-db-password"})

    assert credentials.require("DB_PASSWORD") == "fake-db-password"

def test_require_raises_for_a_missing_secret(use_secrets):
    """Raise MissingSecret naming the secret and where it was looked for"""
    use_secrets({})

    with pytest.raises(MissingSecret, match=r"DB_PASSWORD isn't in the keyring \(service 'noctis-dev'\)"):
        credentials.require("DB_PASSWORD")

def test_unknown_source_is_refused():
    """Raise for a SECRETS_SOURCE the seam has no store for"""
    with pytest.raises(ValueError, match="Unknown SECRETS_SOURCE 'vault'"):
        credentials.configure("dev", "vault")

def test_configure_again_forgets_cached_values(use_secrets):
    """Start with an empty cache after configure, so a new environment never sees the old one's secrets"""
    use_secrets({"FMP_API_KEY": "fake-dev-key"}, environment="dev")
    credentials.get("FMP_API_KEY")

    use_secrets({"FMP_API_KEY": "fake-test-key"}, environment="test")

    assert credentials.get("FMP_API_KEY") == "fake-test-key"

def test_value_read_is_masked(use_secrets):
    """Hide every value the seam returns in later log lines and messages"""
    use_secrets({"FMP_API_KEY": "fake-fmp-key"})

    credentials.get("FMP_API_KEY")

    assert redact("key fake-fmp-key refused") == "key ******** refused"

def test_secret_too_short_to_mask_is_returned_with_a_warning(caplog, use_secrets):
    """Return a secret shorter than MIN_MASK_CHARS, unmasked, and warn once by name to use a longer one"""
    use_secrets({"DB_PASSWORD": "abc"})

    values = (credentials.get("DB_PASSWORD"), credentials.get("DB_PASSWORD"))

    assert values == ("abc", "abc")
    assert redact("abc") == "abc"
    assert caplog.text.count("DB_PASSWORD is too short to mask") == 1

def test_webhook_url_without_a_token_part_is_masked_whole(use_secrets):
    """Mask a webhook URL whose path has fewer than two parts as a whole, without failing"""
    use_secrets({"DISCORD_CRITICAL_HOOK": "https://example.com/hook"})

    credentials.get("DISCORD_CRITICAL_HOOK")

    assert redact("post to https://example.com/hook") == "post to ********"

def test_webhook_token_is_masked_on_its_own(use_secrets):
    """Hide the webhook URL's token part even when it shows up without the rest of the URL"""
    use_secrets({"DISCORD_CRITICAL_HOOK": HOOK})

    credentials.get("DISCORD_CRITICAL_HOOK")

    assert redact(f"{HOOK} and fake-webhook-token") == "******** and ********"

def test_where_names_the_store(use_secrets):
    """Say which store and service the secrets come from"""
    use_secrets({}, environment="test")

    assert credentials.where() == "the keyring (service 'noctis-test')"

def test_alpaca_key_names_follow_the_trading_mode():
    """Return the key and secret names for one trading mode"""
    assert alpaca_key_names("paper") == ("ALPACA_API_KEY_PAPER", "ALPACA_SECRET_KEY_PAPER")
