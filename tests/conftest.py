"""
conftest.py
Setup shared by every test: each test starts with no secret store configured and no masked values; fake_store makes
credentials' store read a fake, and use_secrets also configures credentials with it; use_features replaces the features;
capture_critical keeps the critical alerts modules send instead of posting them
"""

#Third Party Libraries
import pytest

#Local Imports
import credentials
import logger
import ml
from credentials import seam
from credentials.stores import STORES, KeyringStore
from ml.features import Feature

FAKE_SOURCE = "keyring"

class FakeKeyring:
    """Stands in for the credential store module: {(service, name): value}, keeps each read, raises the queued errors
    first"""

    def __init__(self, values=None, errors=()):
        self.values = dict(values or {})
        self.errors = list(errors)
        self.reads = []

    def get_password(self, service, name):
        self.reads.append((service, name))
        if self.errors:
            raise self.errors.pop(0)
        return self.values.get((service, name))

    def set_password(self, service, name, value):
        self.values[(service, name)] = value

@pytest.fixture(autouse=True)
def fresh_secrets(monkeypatch):
    """Give each test an unconfigured secret store and an empty set of masked values"""
    monkeypatch.setattr(logger, "_masked", logger.MaskedValues())
    monkeypatch.setattr(seam, "_current", seam.Credentials())

@pytest.fixture
def fake_store(monkeypatch):
    """Return a function that makes the real store read a fake holding {name: value} for one environment (without
    configuring credentials), and returns the fake"""
    def install(values=None, errors=(), environment="dev") -> FakeKeyring:
        backend = FakeKeyring({(f"noctis-{environment}", name): value for name, value in (values or {}).items()},
                              errors)
        monkeypatch.setitem(STORES, FAKE_SOURCE, lambda service: KeyringStore(service, backend=backend))
        return backend

    return install

@pytest.fixture
def use_secrets(fake_store):
    """Return a function that points credentials at a fake store holding {name: value} for one environment, and
    returns the fake"""
    def configure(values=None, errors=(), environment="dev") -> FakeKeyring:
        backend = fake_store(values, errors, environment)
        credentials.configure(environment, FAKE_SOURCE)
        return backend

    return configure

@pytest.fixture
def capture_critical(monkeypatch):
    """Return a function that makes the named modules' send keep their critical messages in one list (returned)
    instead of posting; other kinds are dropped. It catches calls made through the module's send name only: an
    alert default bound at import, like partial(send, "critical"), still holds the real send, so pass a fake instead"""
    sent = []

    def record(kind, message, asset=None):
        if kind == "critical":
            sent.append(message)

    def capture(*modules) -> list:
        for module in modules:
            monkeypatch.setattr(f"{module}.send", record)
        return sent

    return capture

@pytest.fixture
def use_features(monkeypatch):
    """Return a function that replaces the stock features with {name: function}, each reading `candles` candles"""
    def replace(functions: dict, candles: int = 0):
        stock = {name: Feature(function, candles=candles) for name, function in functions.items()}
        monkeypatch.setattr(ml.features, "FEATURES", {"stock": stock})

    return replace
