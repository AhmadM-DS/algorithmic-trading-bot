"""
stores.py
Where secrets are kept: one store per SECRETS_SOURCE, each read one secret at a time by name
"""

#Third Party Libraries
import keyring

SERVICE_PREFIX = "noctis-"
READER_SERVICE = "noctis-reader"

def service_name(environment: str) -> str:
    """Return the keyring service an environment's secrets live under

    Parameters:
        environment (str): "dev", "test" or "prod"

    Returns:
        The service name, e.g. "noctis-dev"
    """
    return f"{SERVICE_PREFIX}{environment}"

class KeyringStore:
    """Secrets in the operating system's credential store, one entry per secret under the secret's name

    read and write raise keyring.errors.KeyringError when the store can't be used.
    """

    def __init__(self, service: str, backend=keyring):
        self.service = service
        self.backend = backend

    @property
    def where(self) -> str:
        """Say where the secrets are, for log lines and alerts (never a value)"""
        return f"the keyring (service {self.service!r})"

    def read(self, name: str) -> str | None:
        """Return the stored value, or None when there's no entry

        Parameters:
            name (str): The secret's name

        Returns:
            The value, or None
        """
        return self.backend.get_password(self.service, name)

    def write(self, name: str, value: str):
        """Store value under name, replacing what was there

        Parameters:
            name (str): The secret's name
            value (str): The secret
        """
        self.backend.set_password(self.service, name, value)

STORES = {"keyring": KeyringStore}
