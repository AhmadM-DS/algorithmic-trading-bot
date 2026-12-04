"""
entry.py
The entry slot in the engine: score each buy just before its review, and alert once when the entry model starts
failing and once when it scores a buy again
"""

#Standard Library
from dataclasses import replace

#Local Imports
import ml
from engine.candidates import Candidate
from engine.errors import Failures
from logger import signals_log

KEY = "entry_model"
"""The one thing EntryWatch tracks: the entry model as a whole"""

def score(candidate: Candidate, entry_model, result) -> Candidate:
    """Return the buy with the entry model's Verdict, counting it (and its error) in the review's result

    ml.screen_entry never raises, so scoring can't stop a review. Only buys are scored; the caller never passes a
    sell.

    Parameters:
        candidate (Candidate): A buy
        entry_model (object | None): The entry model built at startup; None scores nothing
        result (ReviewRun): The review's counts; updated in place

    Returns:
        The Candidate with its verdict, or as it was when entry_model is None
    """
    if entry_model is None:
        return candidate
    verdict = ml.screen_entry(candidate.signal, candidate.features, entry_model)
    result.scored += 1
    if verdict.error is not None:
        result.errors += 1
        result.entry_model_errors.append(verdict.error)
    return replace(candidate, verdict=verdict)

class EntryWatch(Failures):
    """Whether the entry model is failing now; empty after a restart"""

    def update(self, result, name: str) -> list:
        """Record one cycle's scoring and return the messages to alert

        A cycle that scored no buy (none came, or the review never ran) changes nothing, so a failing model is
        never called working because no buy came.

        Parameters:
            result (ReviewRun | None): The review's counts, None when the review didn't run
            name (str): The entry model's NAME, for the message

        Returns:
            A list of 0 or 1 messages
        """
        if result is None or not result.scored:
            return []
        errors = result.entry_model_errors
        new, recovered = self.change([KEY] if errors else [], [] if errors else [KEY])
        if new:
            signals_log.error("The entry model failed", exc_info=errors[0])
            return [f"The entry model failed ({name}): {type(errors[0]).__name__}: {errors[0]}. Every buy passes "
                    "without it until it works."]
        if recovered:
            return [f"The entry model ({name}) works again: buys are scored."]
        return []
