"""
conftest.py
Setup shared by every test: each test starts with no secret store configured and no masked values; fake_store makes
credentials' store read a fake, and use_secrets also configures credentials with it
"""

#Third Party Libraries
import pytest

#Local Imports
import credentials
import logger
from credentials import seam
from credentials.stores import STORES, KeyringStore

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
