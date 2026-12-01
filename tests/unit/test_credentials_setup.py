"""
test_credentials_setup.py
Unit tests for the secret setup steps behind scripts/set_secrets.py: list what's set, ask for each secret, never show
a value
"""

#Third Party Libraries
from keyring.errors import KeyringLocked, PasswordSetError

#Local Imports
from config.constants import MIN_MASK_CHARS
from credentials.setup import run_setup

NAMES = ("DB_PASSWORD", "FMP_API_KEY")

class FakeStore:
    """Stands in for a KeyringStore: {name: value}, with queued read or write errors"""
    where = "the keyring (service 'noctis-dev')"

    def __init__(self, values=None, read_error=None, write_errors=None):
        self.values = dict(values or {})
        self.read_error = read_error
        self.write_errors = dict(write_errors or {})

    def read(self, name):
        if self.read_error is not None:
            raise self.read_error
        return self.values.get(name)

    def write(self, name, value):
        if name in self.write_errors:
            raise self.write_errors[name]
        self.values[name] = value

class Answers:
    """Stands in for getpass: answers each prompt in turn, and keeps the prompts"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0)

def setup(store, answers):
    """Run the setup with fakes; return (exit code, printed lines)"""
    lines = []
    code = run_setup(store, NAMES, prompt=answers, out=lines.append, is_terminal=lambda: True)
    return code, lines

def test_each_secret_is_listed_as_set_or_missing():
    """Print each secret's name with set or missing before asking anything"""
    store = FakeStore({"DB_PASSWORD": "fake-db-password"})

    _, lines = setup(store, Answers("", ""))

    assert lines[:3] == ["Secrets in the keyring (service 'noctis-dev'):", "  DB_PASSWORD: set",
                         "  FMP_API_KEY: missing"]

def test_blank_stored_value_is_listed_as_missing():
    """List a blank stored value as missing, as the bot treats it"""
    store = FakeStore({"DB_PASSWORD": "  ", "FMP_API_KEY": "fake-fmp-key"})

    code, lines = setup(store, Answers("", ""))

    assert lines[1] == "  DB_PASSWORD: missing"
    assert (code, lines[-1]) == (1, "Still missing: DB_PASSWORD")

def test_blank_answer_keeps_the_stored_value():
    """Treat an answer of only spaces like Enter: keep what's stored"""
    store = FakeStore({"DB_PASSWORD": "fake-db-password", "FMP_API_KEY": "fake-fmp-key"})

    setup(store, Answers("   ", ""))

    assert store.values["DB_PASSWORD"] == "fake-db-password"

def test_no_value_is_ever_printed_or_shown_in_a_prompt():
    """Never print a stored or typed value, nor put one in a prompt"""
    store = FakeStore({"DB_PASSWORD": "fake-db-password"})
    answers = Answers("", "fake-fmp-key")

    _, lines = setup(store, answers)

    shown = "\n".join(lines + answers.prompts)
    assert "fake-db-password" not in shown and "fake-fmp-key" not in shown

def test_enter_keeps_the_stored_value():
    """Leave a stored secret alone when the answer is empty"""
    store = FakeStore({"DB_PASSWORD": "fake-db-password", "FMP_API_KEY": "fake-fmp-key"})

    code, _ = setup(store, Answers("", ""))

    assert (code, store.values) == (0, {"DB_PASSWORD": "fake-db-password", "FMP_API_KEY": "fake-fmp-key"})

def test_typed_value_is_saved_without_surrounding_spaces():
    """Save what was typed, trimmed, so a pasted key's trailing space or newline isn't kept"""
    store = FakeStore()

    code, _ = setup(store, Answers(" fake-db-password ", "fake-fmp-key\n"))

    assert (code, store.values) == (0, {"DB_PASSWORD": "fake-db-password", "FMP_API_KEY": "fake-fmp-key"})

def test_secret_still_missing_at_the_end_fails_the_run():
    """Return 1 and name each secret still missing when the run ends"""
    store = FakeStore({"DB_PASSWORD": "fake-db-password"})

    code, lines = setup(store, Answers("", ""))

    assert code == 1
    assert lines[-1] == "Still missing: FMP_API_KEY"

def test_unreadable_store_stops_before_asking():
    """Print the store error and return 1 without asking for anything"""
    answers = Answers()

    code, lines = setup(FakeStore(read_error=KeyringLocked("locked")), answers)

    assert (code, answers.prompts) == (1, [])
    assert lines[-1] == "Couldn't read the keyring (service 'noctis-dev'): KeyringLocked: locked"

def test_value_too_short_to_mask_is_not_saved():
    """Refuse a value shorter than MIN_MASK_CHARS, which logs and alerts couldn't hide; save the rest, return 1"""
    store = FakeStore()

    code, lines = setup(store, Answers("abc", "fake-fmp-key"))

    assert (code, store.values) == (1, {"FMP_API_KEY": "fake-fmp-key"})
    assert (f"DB_PASSWORD is too short to hide in logs and alerts (under {MIN_MASK_CHARS} characters); not saved, use "
            "a longer one") in lines

def test_setup_refuses_outside_a_real_terminal():
    """Stop before asking anything when the input isn't a real terminal, where typed values could show"""
    answers, lines = Answers(), []

    code = run_setup(FakeStore(), NAMES, prompt=answers, out=lines.append, is_terminal=lambda: False)

    assert (code, answers.prompts) == (1, [])
    assert lines == ["Run this in a terminal window (PowerShell or Command Prompt): here typed values could show on "
                     "screen"]

def test_failed_save_is_reported_and_the_others_still_saved():
    """Report a secret the store wouldn't save, still save the rest, and return 1"""
    store = FakeStore(write_errors={"DB_PASSWORD": PasswordSetError("refused")})

    code, lines = setup(store, Answers("fake-db-password", "fake-fmp-key"))

    assert (code, store.values) == (1, {"FMP_API_KEY": "fake-fmp-key"})
    assert "Couldn't save DB_PASSWORD: PasswordSetError: refused" in lines
