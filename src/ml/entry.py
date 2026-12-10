"""
entry.py
The entry slot: every buy passes through it just before its risk review, and an entry model only filters buys
"""

#Standard Library
from dataclasses import dataclass
import numbers

#Local Imports
from ml.builder import FeatureSet
from strategies import Signal

MODEL_VERSION_LENGTH = 20
"""The size of signals.model_version (the entry model's)"""

@dataclass(frozen=True)
class Verdict:
    """The entry slot's answer for one buy: passed, the probability of a win, which model answered, and any error"""
    passed: bool
    probability: float | None
    model_version: str | None
    error: Exception | None = None

class PassAll:
    """The empty entry slot: passes every buy and gives no probability"""
    NAME = "pass_all"
    VERSION = "1.0.0"

    def predict(self, signal: Signal, features: dict) -> tuple:
        """Pass every signal with no probability

        Parameters:
            signal (Signal): The buy
            features (dict): Its features

        Returns:
            (True, None)
        """
        return True, None

ENTRY_MODELS = {PassAll.NAME: PassAll}
"""Every entry model the slot can run, by the name ENTRY_MODEL picks"""

def screen_entry(signal: Signal, features: FeatureSet, entry_model) -> Verdict:
    """Ask the entry model about one buy

    Only buys are ever asked. Never raises: a model that raises, or answers what can't be saved, passes the buy with
    no probability or model_version, and the error is on the Verdict.

    Parameters:
        signal (Signal): The strategy's buy
        features (FeatureSet): The features built for it
        entry_model (object): An entry model from ENTRY_MODELS, built once at startup

    Returns:
        The Verdict
    """
    try:
        model_version = f"{entry_model.NAME} {entry_model.VERSION}"
        if len(model_version) > MODEL_VERSION_LENGTH:
            raise ValueError(f"Model version {model_version!r} is {len(model_version)} characters. Expected at most "
                             f"{MODEL_VERSION_LENGTH} (signals.model_version)")
        passed, probability = _checked(entry_model.predict(signal, dict(features.values)))
    except Exception as error:
        return Verdict(True, None, None, error)
    return Verdict(passed, probability, model_version)

def _checked(answer) -> tuple:
    """Return the model's (passed, probability) when it can be saved, else raise ValueError"""
    if not (isinstance(answer, tuple) and len(answer) == 2):
        raise ValueError(f"Model answered {answer!r}. Expected (passed, probability)")
    passed, probability = answer
    if not isinstance(passed, bool):
        raise ValueError(f"Model's passed is {passed!r}. Expected True or False")
    if probability is None:
        return passed, None
    if (isinstance(probability, bool) or not isinstance(probability, numbers.Real)
            or not 0 <= probability <= 1):
        raise ValueError(f"Model's probability is {probability!r}. Expected a number from 0 to 1, or None")
    return passed, float(probability)
